import logging

from django.contrib import admin, messages as django_messages
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.db import transaction
from django.db.models import Count, Max
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from . import notify
from .admin_filters import MissingDetailFilter, TextSearchPanel
from .forms import QasidaAdminForm
from .ocr_tool import OcrUploadForm, run_ocr
from .tasks import enrich_qasida
from .textdiff import highlight_differences

admin.site.site_header = "Qasida Library"
admin.site.site_title = "Qasida Library"
admin.site.index_title = "Library administration"
from .models import (DeletedSource, Collection, ContactMessage, Contribution, Dedication,
                     DuplicateLink, Tag, Poet, Qasida, QasidaImage,
                     QasidaMedia, ReaderProfile, Suggestion, SourceWebsite)

logger = logging.getLogger(__name__)


class LibraryAdmin(admin.ModelAdmin):
    """
    House style for every list in this admin.

    Twenty rows to a page: enough to judge a batch at a glance, few enough to
    reach the controls without scrolling far. The template adds a second set
    of pagination controls above the grid, so moving through a long list does
    not mean scrolling to the bottom and back to the top for every page.
    """

    list_per_page = 20
    change_list_template = 'admin/qasida_change_list.html'


@admin.register(Tag)
class TagAdmin(LibraryAdmin):
    """
    The tag vocabulary, arranged by which axis each tag belongs to.

    Category is editable straight from the list, because filing tags is done
    in batches after a crawl rather than one at a time.
    """

    list_display = ('name', 'category', 'reader_sees', 'use_count')
    list_editable = ('category',)
    list_filter = ('category',)
    list_display_links = ('name',)
    search_fields = ('name',)
    ordering = ('category', 'name')
    actions = ['refile_by_name']

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_uses=Count('qasidas'))

    @admin.display(description='Shown to readers as')
    def reader_sees(self, obj):
        """The label the site prints, once the taxonomy prefix is dropped."""
        return obj.label

    @admin.display(description='Qasidas', ordering='_uses')
    def use_count(self, obj):
        return obj._uses

    @admin.action(description="Re-file by name (overwrites the current group)", permissions=['change'])
    def refile_by_name(self, request, queryset):
        """
        Run the naming rules over the selected tags again.

        Filing normally happens once, when a tag is first created, and is left
        alone afterwards so an editor's choice is not undone. This is the way
        back: useful after a crawl brings in a batch of new tags, or when the
        rules themselves have been extended.
        """
        changed = 0
        for tag in queryset:
            filed = Tag.classify(tag.name)
            if filed != tag.category:
                tag.category = filed
                tag.save(update_fields=['category'])
                changed += 1
        self.message_user(
            request,
            f"Re-filed {changed} of {queryset.count()} tag(s). The rest were "
            f"already where the rules put them.")

class QasidaImageInline(admin.TabularInline):
    model = QasidaImage
    extra = 0
    fields = ('image', 'caption', 'position', 'source_url')


class QasidaMediaInline(admin.TabularInline):
    model = QasidaMedia
    extra = 1
    fields = ('url', 'title', 'position', 'recognised_id')
    readonly_fields = ('recognised_id',)
    verbose_name = 'recording'
    verbose_name_plural = 'recordings (paste YouTube links)'

    @admin.display(description='Video id')
    def recognised_id(self, obj):
        # Shows whether the pasted link was understood, without saving first.
        return obj.video_id or '—'

@admin.register(Qasida)
class QasidaAdmin(LibraryAdmin):
    list_display = ('title', 'review_state', 'author', 'dedicated_to',
                    'collection', 'language', 'source_site', 'text_quality',
                    'scan_count', 'has_latin', 'has_translation', 'saved_count')
    # The typed filters come first: author and tag have too many distinct
    # values for Django's default link-per-value rendering.
    list_filter = (TextSearchPanel, MissingDetailFilter, 'review_state',
                   'collection', 'dedicated_to', 'source_site', 'language',
                   'text_quality', 'translation_origin')
    search_help_text = ('Searches title, Arabic title, poet, dedication, lyrics '
                        'and transliteration. '
                        'Need to read a scan? Use the Extract text tool at ./ocr-tool/')
    actions = ['approve_for_display', 'send_back_for_review', 'reject_qasidas',
               'enrich_selected', 'enrich_selected_overwrite',
               'add_to_collection', 'remove_from_collection']
    search_fields = ('title', 'native_title', 'author__name', 'dedicated_to__name',
                     'lyrics', 'transliteration')
    list_select_related = ('source_site', 'collection', 'dedicated_to', 'author')
    # Searchable dropdowns with a + beside them: pick an existing value, or add
    # one without leaving the page.
    autocomplete_fields = ('author', 'dedicated_to')
    # Tags were a two-pane box with arrows holding all 65 at once, so choosing
    # a metre meant scrolling past the languages. The form offers one control
    # per axis instead and folds them back into the single relation on save.
    form = QasidaAdminForm
    # Named explicitly because LibraryAdmin sets one: with change_list_template
    # set, Django never looks for admin/core/qasida/change_list.html, so the
    # Extract text button that template adds was never rendered. That template
    # now extends the project's own change list, so this keeps the second set
    # of pagination controls as well.
    change_list_template = 'admin/core/qasida/change_list.html'

    # The form in sections an editor works through in turn, each of which can
    # be folded away once done (see admin.js). A field no section names still
    # appears, under "Other details", so adding one to the model cannot make
    # it vanish from the form.
    SECTIONS = (
        ('The work', ('title', 'slug', 'native_title', 'author', 'dedicated_to', 'language')),
        ('The text', ('lyrics', 'transliteration', 'translation', 'translation_origin',
                      'text_quality')),
        ('Tags', tuple(name for name, _ in QasidaAdminForm.TAG_FIELDS)
         + ('new_tags', 'new_tags_axis')),
        ('Where it comes from', ('source_url', 'source_site')),
        ('Collection', ('collection', 'collection_position')),
        ('Review', ('review_state', 'reviewed_at')),
    )

    def get_fieldsets(self, request, obj=None):
        fields = self.get_fields(request, obj)
        fieldsets, placed = [], set()
        for title, names in self.SECTIONS:
            present = [name for name in names if name in fields]
            placed.update(present)
            if present:
                fieldsets.append((title, {'fields': present, 'classes': ('q-form-section',)}))
        rest = [name for name in fields if name not in placed]
        if rest:
            fieldsets.append(('Other details', {'fields': rest, 'classes': ('q-form-section',)}))
        return fieldsets

    def get_fields(self, request, obj=None):
        """Leave out any tag axis nothing is filed under.

        An empty control is noise on a form this long, and the form's own
        save path uses the same rule, so an axis that is not shown keeps
        whatever the work already carries rather than being cleared.
        """
        fields = super().get_fields(request, obj)
        offered = {name for name, _ in QasidaAdminForm.populated_axes()}
        return [name for name in fields
                if not name.startswith('tags_') or name in offered]
    inlines = [QasidaMediaInline, QasidaImageInline]

    def get_queryset(self, request):
        # Annotated once for the whole page rather than counted per row.
        return super().get_queryset(request).annotate(
            _saves=Count('favourited_by', distinct=True),
            _scans=Count('images', distinct=True))

    @admin.display(description='Scans', ordering='_scans')
    def scan_count(self, obj):
        return obj._scans

    @admin.display(description='Saved by', ordering='_saves')
    def saved_count(self, obj):
        """How many readers keep this. Sortable, so the column doubles as a
        way to find what is worth reviewing or correcting first."""
        return obj._saves

    @admin.display(description='Latin', boolean=True)
    def has_latin(self, obj):
        return bool(obj.transliteration)

    @admin.display(description='Translated', boolean=True)
    def has_translation(self, obj):
        return bool(obj.translation)

    @admin.action(description="Approve for display on the site", permissions=['change'])
    def approve_for_display(self, request, queryset):
        count = queryset.update(review_state=Qasida.REVIEW_APPROVED,
                                reviewed_at=timezone.now())
        self.message_user(request, f"{count} qasida(s) approved and now visible to readers.")

    @admin.action(description="Send back to Awaiting review", permissions=['change'])
    def send_back_for_review(self, request, queryset):
        count = queryset.update(review_state=Qasida.REVIEW_PENDING, reviewed_at=None)
        self.message_user(request, f"{count} qasida(s) hidden again pending review.")

    @admin.action(description="Transliterate and translate (fill blanks only)", permissions=['change'])
    def enrich_selected(self, request, queryset):
        for qasida in queryset:
            enrich_qasida.delay(qasida.pk, False)
        self.message_user(
            request,
            f"Queued {queryset.count()} qasida(s). The worker fills in the blanks; "
            f"reload in a moment to see them.")

    @admin.action(description="Transliterate and translate (redo, overwrites)", permissions=['change'])
    def enrich_selected_overwrite(self, request, queryset):
        for qasida in queryset:
            enrich_qasida.delay(qasida.pk, True)
        self.message_user(
            request,
            f"Queued {queryset.count()} qasida(s) for a full redo. A translation "
            f"published by a source is replaced too.")

    def get_urls(self):
        # An extra admin page rather than a separate app, so it inherits the
        # admin's login, styling and breadcrumbs.
        return [
            path('ocr-tool/', self.admin_site.admin_view(self.ocr_tool_view),
                 name='core_qasida_ocr_tool'),
            path('translate/', self.admin_site.admin_view(self.translate_start_view),
                 name='core_qasida_translate'),
            path('to-script/', self.admin_site.admin_view(self.to_script_start_view),
                 name='core_qasida_to_script'),
            path('<int:object_id>/ocr-scans/', self.admin_site.admin_view(self.ocr_scans_start_view),
                 name='core_qasida_ocr_scans'),
            path('translate/<str:job>/', self.admin_site.admin_view(self.translate_status_view),
                 name='core_qasida_translate_status'),
        ] + super().get_urls()

    def translate_start_view(self, request):
        """
        Start translating the lyrics as they stand in the form.

        Takes the text from the form rather than from the database, so an
        edit made a moment ago and not yet saved is what gets translated.
        Answers with the language it detected, which engine will translate
        it, and a job to ask after.
        """
        from .langdetect import detect
        from .tasks import translate_lyrics
        from .translating import available_source_codes, engine_for

        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])
        if not self.has_change_permission(request):
            raise PermissionDenied
        text = (request.POST.get('lyrics') or '').strip()
        field_says = (request.POST.get('language') or '').strip()
        from . import gemini

        model = (request.POST.get('model') or '').strip() or None
        if model and model not in gemini.models():
            return JsonResponse({'error': f'Unknown model {model}.'}, status=400)

        code, name, how = detect(text)
        if gemini.enabled():
            # Gemini reads any language or script, a romanised text included.
            if not text:
                return JsonResponse({'error': 'Nothing to translate: the lyrics are empty.'}, status=400)
            if code == 'en':
                return JsonResponse({'error': f'Nothing to translate: {how}.'}, status=400)
            job = translate_lyrics.delay(text, code or '', model)
            label = gemini.engine_label(model)
            return JsonResponse({'job': job.id, 'language': name or 'unknown', 'engine': label,
                                 'note': f'Sent to {label} (any language, English out).'})
        if code in (None, 'en', 'latin'):
            return JsonResponse({'error': f'Nothing to translate: {how}.'}, status=400)
        if code not in available_source_codes():
            return JsonResponse({'error': f'The lyrics look {name}, and no {name} model '
                                          f'is installed.'}, status=400)
        note = f'Detected {name}, because {how}.'
        if field_says and field_says.lower() != name.lower():
            note += f' The Language field says {field_says}.'
        job = translate_lyrics.delay(text, code)
        return JsonResponse({'job': job.id, 'language': name, 'engine': engine_for(code),
                             'note': note})

    def to_script_start_view(self, request):
        """Start writing a transliteration back in the poem's original script (Arabic, Urdu ...), with Gemini."""
        from . import gemini
        from .tasks import restore_script

        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])
        if not self.has_change_permission(request):
            raise PermissionDenied
        if not gemini.enabled():
            return JsonResponse({'error': 'This needs Gemini: GEMINI_API_KEY is not set.'}, status=400)
        text = (request.POST.get('text') or '').strip()
        language = (request.POST.get('language') or '').strip()
        model = (request.POST.get('model') or '').strip() or None
        if not text:
            return JsonResponse({'error': 'Nothing to convert: the transliteration is empty.'}, status=400)
        if not language:
            return JsonResponse({'error': 'Fill in the Language field first (Arabic, Urdu ...).'}, status=400)
        if model and model not in gemini.models():
            return JsonResponse({'error': f'Unknown model {model}.'}, status=400)
        job = restore_script.delay(text, language, model)
        label = gemini.engine_label(model)
        return JsonResponse({'job': job.id, 'language': language, 'engine': label,
                             'note': f'Sent to {label}.'})

    def ocr_scans_start_view(self, request, object_id):
        """Start reading this qasida's saved scans with Gemini, for the button beside the lyrics. Nothing is saved."""
        from . import gemini
        from .tasks import ocr_scans_with_gemini

        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])
        if not self.has_change_permission(request):
            raise PermissionDenied
        if not gemini.enabled():
            return JsonResponse({'error': 'This needs Gemini: GEMINI_API_KEY is not set.'}, status=400)
        count = QasidaImage.objects.filter(qasida_id=object_id).count()
        if not count:
            return JsonResponse({'error': 'This qasida has no saved scans. Add them under the scans '
                                          'section and save first.'}, status=400)
        model = (request.POST.get('model') or '').strip() or None
        if model and model not in gemini.models():
            return JsonResponse({'error': f'Unknown model {model}.'}, status=400)
        language = (request.POST.get('language') or '').strip()
        job = ocr_scans_with_gemini.delay(object_id, language, model)
        label = gemini.engine_label(model)
        return JsonResponse({'job': job.id, 'engine': label, 'pages': count,
                             'note': f'Sent {count} scan(s) to {label}.'})

    def render_change_form(self, request, context, *args, **kwargs):
        from . import gemini
        context['gemini_models'] = gemini.models() if gemini.enabled() else []
        obj = context.get('original')
        # Only offered once the scans are saved: the worker reads them from storage, not from the form.
        if gemini.enabled() and obj is not None and obj.pk and obj.images.exists():
            context['ocr_scans_url'] = reverse('admin:core_qasida_ocr_scans', args=[obj.pk])
        return super().render_change_form(request, context, *args, **kwargs)

    def translate_status_view(self, request, job):
        """How a translation job is getting on, and its draft once done."""
        from celery.result import AsyncResult

        if not self.has_change_permission(request):
            raise PermissionDenied
        result = AsyncResult(job)
        if result.state == 'SUCCESS':
            value = result.result or {}
            if 'ocr' in value:
                if not value['ocr']:
                    reason = value.get('error') or 'it returned nothing'
                    return JsonResponse({'state': 'failed', 'error': f'Reading the scans failed: {reason}.'})
                return JsonResponse({'state': 'done', **value})
            if value.get('script'):
                return JsonResponse({'state': 'done', **value})
            if not value.get('translation'):
                reason = value.get('error') or 'it returned nothing for this text'
                return JsonResponse({'state': 'failed',
                                     'error': f'The translation failed: {reason}. The worker '
                                              f'log has the details.'})
            return JsonResponse({'state': 'done', **value})
        if result.state in ('FAILURE', 'REVOKED'):
            return JsonResponse({'state': 'failed',
                                 'error': 'The translation failed on the worker; see its log.'})
        return JsonResponse({'state': 'working'})

    def ocr_tool_view(self, request):
        """Read text off an uploaded PDF or screenshot, for pasting into a record."""
        text, notes, job = '', [], None
        if request.method == 'POST':
            form = OcrUploadForm(request.POST, request.FILES)
            if form.is_valid() and form.gemini_model() is not None:
                # Gemini runs on the worker; the page asks after the job and shows the text when it is in.
                import base64
                from .tasks import ocr_upload_with_gemini

                data = base64.b64encode(form.cleaned_data['upload'].read()).decode('ascii')
                job = ocr_upload_with_gemini.delay(data, form.language_name(), form.gemini_model() or None).id
            elif form.is_valid():
                try:
                    text, notes = run_ocr(
                        form.cleaned_data['upload'],
                        form.cleaned_data['language'],
                        form.cleaned_data['keep_script_only'],
                        form.cleaned_data['page_segmentation'],
                    )
                except Exception as e:
                    notes = [f"Could not read that file: {type(e).__name__}: {e}"]
        else:
            form = OcrUploadForm()

        return render(request, 'admin/core/qasida/ocr_tool.html', {
            **self.admin_site.each_context(request),
            'title': 'Extract text from a PDF or image',
            'form': form,
            'extracted_text': text,
            'notes': notes,
            'job_status_url': reverse('admin:core_qasida_translate_status', args=[job]) if job else '',
            'opts': self.model._meta,
        })

    def save_model(self, request, obj, form, change):
        """Derive the missing fields whenever an editor saves a work by hand."""
        super().save_model(request, obj, form, change)
        if not obj.transliteration or not obj.translation:
            # After the admin's transaction commits: queued inside it, the
            # worker could look for a brand-new work before it existed, find
            # nothing, and the enrichment the editor was promised never ran.
            pk = obj.pk
            transaction.on_commit(lambda: enrich_qasida.delay(pk, False))

    @admin.action(description="Add selected to a collection…", permissions=['change'])
    def add_to_collection(self, request, queryset):
        """
        Attach the selected works to a collection, creating one if asked.

        Positions continue from whatever the collection already holds, so an
        existing reading order is not disturbed.
        """
        if 'apply' in request.POST:
            name = (request.POST.get('new_collection') or '').strip()
            chosen = request.POST.get('collection')

            if name:
                collection, _ = Collection.objects.get_or_create(name=name)
            elif chosen:
                collection = Collection.objects.filter(pk=chosen).first()
            else:
                collection = None

            if collection is None:
                self.message_user(request, "Pick a collection or type a name for a new one.",
                                  level='warning')
                return None

            start = (collection.parts.aggregate(top=Max('collection_position'))['top'] or 0)
            # Works already in this collection keep their place: renumbering
            # them to the end would scramble a reading order someone set.
            joining = list(queryset.select_related(None).exclude(collection=collection)
                           .order_by('title').only('pk', 'title'))
            for offset, qasida in enumerate(joining, start=1):
                qasida.collection = collection
                qasida.collection_position = start + offset
            # One statement per batch rather than a full save per work: a save
            # rebuilds the search text from the whole text, and none of that
            # depends on which collection a work sits in.
            Qasida.objects.bulk_update(joining, ['collection', 'collection_position'],
                                       batch_size=500)

            already = queryset.count() - len(joining)
            message = (f"Added {len(joining)} work(s) to “{collection.name}”, "
                       f"numbered from {start + 1}.")
            if already:
                message += f" {already} were already in it and kept their place."
            self.message_user(request, message)
            return redirect(request.get_full_path())

        return render(request, 'admin/core/qasida/add_to_collection.html', {
            **self.admin_site.each_context(request),
            'title': 'Add to a collection',
            'queryset': queryset,
            'collections': Collection.objects.annotate(n=Count('parts')).order_by('name'),
            'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
            'opts': self.model._meta,
        })

    @admin.action(description="Remove selected from their collection", permissions=['change'])
    def remove_from_collection(self, request, queryset):
        count = queryset.update(collection=None, collection_position=None)
        self.message_user(request, f"Removed {count} work(s) from their collection. "
                                   f"The works themselves are untouched.")

    @admin.action(description="Reject (keep, never display)", permissions=['change'])
    def reject_qasidas(self, request, queryset):
        count = queryset.update(review_state=Qasida.REVIEW_REJECTED,
                                reviewed_at=timezone.now())
        self.message_user(request, f"{count} qasida(s) rejected.")

@admin.register(DuplicateLink)
class DuplicateLinkAdmin(LibraryAdmin):
    """
    Pairs that read like the same poem, waiting on a ruling.

    Both copies are shown with what each actually carries - original script,
    transliteration, translation, how long the text runs, which site it came
    from - because that is what the choice turns on. Ruling records the
    judgement and nothing else: no row is merged, hidden or deleted, so a wrong
    call costs nothing and can be put back.
    """

    list_display = ('compare', 'likeness', 'one_copy', 'the_other', 'matched_on',
                    'state', 'created_at')
    # LibraryAdmin's list, with a Refresh button beside it.
    change_list_template = 'admin/core/duplicatelink/change_list.html'
    # The titles open each work on its own; the Compare button, and the
    # likeness beside it, open the pair.
    list_display_links = ('likeness',)
    list_filter = ('state', 'matched_on')
    search_fields = ('first__title', 'second__title',
                     'first__native_title', 'second__native_title')
    # No batch "same poem": ruling a pair a duplicate means choosing which
    # copy to keep, which is a decision made with the two in front of you.
    actions = ('mark_distinct', 'reopen')
    readonly_fields = ('comparison', 'state', 'score', 'matched_on', 'created_at',
                       'reviewed_at')
    # The two copies come first and fill the width, because reading them
    # against each other is the whole job. The ruling is made with the buttons
    # on them; the note sits under them, and how the pair was found is folded
    # away until someone wants to know.
    fieldsets = (
        (None, {'fields': ('comparison',), 'classes': ('q-dup-fieldset',)}),
        ('Your ruling', {'fields': ('state', 'note')}),
        ('How this pair was found',
         {'fields': ('score', 'matched_on', 'created_at', 'reviewed_at'),
          'classes': ('collapse',)}),
    )

    def get_urls(self):
        return [
            path('refresh/', self.admin_site.admin_view(self.refresh_view),
                 name='core_duplicatelink_refresh'),
        ] + super().get_urls()

    def refresh_view(self, request):
        """
        Correct the waiting queue and look through the library again.

        Queued for the worker, since it reads every work in full: the editor
        is not held on a page for it. Rulings already made are never touched.
        """
        from .tasks import refresh_duplicates

        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])
        if not self.has_change_permission(request):
            raise PermissionDenied
        refresh_duplicates.delay()
        self.message_user(
            request,
            'Refreshing the duplicates in the background: waiting pairs are read '
            'again in full, copies that are hidden or rejected are left out, and '
            'the library is searched afresh. Your rulings are not touched. '
            'Reload this list in a minute or two.',
            django_messages.SUCCESS)
        return redirect('admin:core_duplicatelink_changelist')

    def get_queryset(self, request):
        # Four related rows are read for every line of this list, so they are
        # fetched with it rather than one query at a time.
        return (super().get_queryset(request)
                .select_related('first', 'first__source_site',
                                'second', 'second__source_site'))

    @staticmethod
    def _layers(work):
        """Which of the three layers this copy actually holds."""
        present = []
        if (work.lyrics or '').strip():
            present.append('original')
        if (work.transliteration or '').strip():
            present.append('transliteration')
        if (work.translation or '').strip():
            present.append('translation')
        return ', '.join(present) or 'no text'

    def _heading(self, work):
        return format_html(
            '<a href="{}"><strong>{}</strong></a><br>'
            '<small>{} &middot; {} &middot; {} characters</small>',
            reverse('admin:core_qasida_change', args=[work.pk]),
            work.title or f'#{work.pk}',
            work.source_site.name if work.source_site_id else 'source unknown',
            self._layers(work),
            len((work.lyrics or work.transliteration or '').strip()),
        )

    @admin.display(description='')
    def compare(self, obj):
        """
        The way into the side-by-side reading.

        It used to be the likeness figure alone - a percentage that did not
        look like a link, beside titles that did and opened something else.
        """
        return format_html('<a class="q-btn-primary q-compare" href="{}">Compare</a>',
                           reverse('admin:core_duplicatelink_change', args=[obj.pk]))

    @admin.display(description='Likeness', ordering='score')
    def likeness(self, obj):
        return f'{obj.score:.0%}'

    @admin.display(description='One copy')
    def one_copy(self, obj):
        return self._heading(obj.first)

    @admin.display(description='The other')
    def the_other(self, obj):
        return self._heading(obj.second)

    RULINGS = {'keep-first', 'keep-second', 'keep-both', 'reopen'}

    def save_model(self, request, obj, form, change):
        """Save the note, then carry out the ruling button that was pressed."""
        super().save_model(request, obj, form, change)
        ruling = request.POST.get('_ruling')
        if ruling not in self.RULINGS:
            return
        note = form.cleaned_data.get('note')
        if ruling in ('keep-first', 'keep-second'):
            work = obj.first if ruling == 'keep-first' else obj.second
            kept, hidden, approved_now = obj.keep(work, note=note)
            message = (f'Kept “{kept}”. “{hidden}” is hidden, not deleted, and its '
                       f'address now leads to the one kept; saved copies, reading '
                       f'history, recordings and tags came across with it.')
            if approved_now:
                message += f' “{kept}” is now on the site in its place.'
            elif kept.review_state != Qasida.REVIEW_APPROVED:
                message += (f' “{kept}” is not on the site yet - it is '
                            f'{kept.get_review_state_display().lower()}.')
            message += self._refreshed(kept)
        elif ruling == 'keep-both':
            obj.keep_both(note=note)
            message = (f'Kept both as different works. Their addresses already '
                       f'differ: /qasida/{obj.first.slug}/ and /qasida/{obj.second.slug}/.')
        else:
            obj.reopen()
            message = 'Ruling undone: both copies are back as they were before it, and the pair is waiting for a ruling.'
            message += self._refreshed(obj.first, obj.second)
        request._q_ruling_message = message

    @staticmethod
    def _refreshed(*works):
        """
        Bring the other pairs up to date after a ruling, and say what changed.

        Keeping one of several copies hides the rest, so the pairs that still
        name a hidden copy go, and the one kept is read again against what
        remains. The ruling is already saved: a failure here must not undo it.
        """
        from . import dedup

        rescored = withdrawn = filed = 0
        try:
            for work in works:
                one, two, three = dedup.refresh_work(work)
                rescored, withdrawn, filed = rescored + one, withdrawn + two, filed + three
        except Exception:
            logger.exception('Refreshing duplicates after a ruling failed')
            return ' The other pairs could not be refreshed just now; use Refresh on the list.'
        parts = []
        if withdrawn:
            parts.append(f'{withdrawn} waiting pair{"s" if withdrawn != 1 else ""} '
                         f'dropped (no longer a copy that exists or alike enough)')
        if filed:
            parts.append(f'{filed} new pair{"s" if filed != 1 else ""} found')
        if rescored:
            parts.append(f'{rescored} re-scored')
        return f' Other pairs refreshed: {", ".join(parts)}.' if parts else ' No other pair changed.'

    def response_change(self, request, obj):
        """After a ruling, straight on to the next pair waiting for one."""
        message = getattr(request, '_q_ruling_message', None)
        if message is None:
            return super().response_change(request, obj)
        self.message_user(request, message, django_messages.SUCCESS)
        following = (DuplicateLink.objects.filter(state=DuplicateLink.STATE_PENDING)
                     .exclude(pk=obj.pk).first())
        if following is not None and request.POST.get('_ruling') != 'reopen':
            return redirect('admin:core_duplicatelink_change', following.pk)
        if request.POST.get('_ruling') == 'reopen':
            return redirect('admin:core_duplicatelink_change', obj.pk)
        return redirect('admin:core_duplicatelink_changelist')

    def _ruling_bar(self, obj, summary):
        """The pair's standing, and the choice that is not tied to one copy."""
        if obj.state == DuplicateLink.STATE_PENDING:
            standing = ''
            action = mark_safe(
                '<button type="submit" name="_ruling" value="keep-both" class="q-btn-ghost" '
                'data-confirm="Keep both as two different works?">Keep both - different poems</button>')
        else:
            if obj.state == DuplicateLink.STATE_DUPLICATE and obj.kept_id:
                standing = format_html('<strong>Ruled a duplicate:</strong> “{}” kept, the other hidden. ',
                                       obj.kept)
            elif obj.state == DuplicateLink.STATE_DUPLICATE:
                standing = mark_safe('<strong>Ruled a duplicate</strong> (no copy chosen). ')
            else:
                standing = mark_safe('<strong>Ruled different works.</strong> ')
            action = mark_safe(
                '<button type="submit" name="_ruling" value="reopen" class="q-btn-ghost" '
                'data-confirm="Undo this ruling? Both copies go back to how they were before it.">'
                'Undo this ruling</button>')
        return format_html(
            '<div class="q-dup-bar"><p class="q-dup-summary">{}{}</p>'
            '<div class="q-dup-bar-actions">'
            '<label class="q-dup-sync"><input type="checkbox" data-dup-sync checked> Scroll together</label>'
            '{}</div></div>', standing, summary, action)

    @admin.display(description='')
    def comparison(self, obj):
        text_a, layer_a = self._shown(obj.first)
        text_b, layer_b = self._shown(obj.second)
        if layer_a == layer_b:
            # Only the words that differ are marked, so the eye goes to them.
            html_a, html_b, differences = highlight_differences(text_a, text_b)
            if differences is None:
                summary = 'Too long to mark the differences; read the two in full.'
            elif differences == 0:
                summary = 'Identical text, once vowel marks and punctuation are set aside.'
            else:
                summary = (f'{differences} difference{"s" if differences != 1 else ""} '
                           f'marked. Vowel marks and punctuation are not counted.')
        else:
            html_a, html_b = text_a, text_b
            summary = ('The two copies hold different layers of the text, so '
                       'their differences are not marked.')
        return format_html(
            '{}<div class="q-dup-compare">{}{}</div>',
            self._ruling_bar(obj, summary),
            self._panel(obj, obj.first, 'keep-first', text_a, layer_a, html_a),
            self._panel(obj, obj.second, 'keep-second', text_b, layer_b, html_b))

    @staticmethod
    def _shown(work):
        """The text a panel shows for this copy, and which layer it is."""
        text = (work.lyrics or '').strip()
        if text:
            return text, 'Original script'
        return (work.transliteration or '').strip(), 'Transliteration (no original held)'

    @staticmethod
    def _panel(link, work, ruling, text, layer, html):
        """
        One copy, as a half of the screen.

        Which layer is being shown is named rather than left to be inferred:
        with one source publishing only a romanisation, two panels can look
        unalike simply because they are not the same layer, which is not a
        reason to call them different poems. `dir="auto"` lets the browser set
        the direction from the text itself, so an Arabic copy reads
        right-to-left beside a Latin one without either being mislabelled.
        """
        if link.kept_id == work.pk:
            choice = mark_safe('<span class="q-dup-verdict q-dup-kept">Kept</span>')
        elif link.kept_id:
            choice = mark_safe('<span class="q-dup-verdict q-dup-hidden">Hidden, leads to the other</span>')
        else:
            other = link.other_than(work)
            choice = format_html(
                '<button type="submit" name="_ruling" value="{}" class="q-btn-primary q-dup-keep" '
                'data-confirm="{}">Keep this one</button>',
                ruling,
                f'Keep “{work.title or work.pk}” and hide “{other.title or other.pk}”? '
                f'Nothing is deleted, and this can be undone.')
        return format_html(
            '<div class="q-dup-side">'
            '<div class="q-dup-head"><div class="q-dup-head-row"><div>'
            '<a href="{}"><strong>{}</strong></a>'
            '<span class="q-dup-meta">{} &middot; {} &middot; {} characters</span>'
            '<span class="q-dup-layer">{}</span></div>{}</div></div>'
            '<div class="q-dup-text q-rtl" dir="auto">{}</div></div>',
            reverse('admin:core_qasida_change', args=[work.pk]),
            work.title or f'#{work.pk}',
            work.source_site.name if work.source_site_id else 'source unknown',
            work.get_review_state_display().lower(),
            len(text), layer, choice, html)

    @admin.action(description='These are different poems (keep both)', permissions=['change'])
    def mark_distinct(self, request, queryset):
        for link in queryset:
            link.keep_both()
        self.message_user(request, f'{queryset.count()} pair(s) recorded as different works; '
                                   f'they will not be raised again.', django_messages.SUCCESS)

    @admin.action(description='Put back for review (undo the ruling)', permissions=['change'])
    def reopen(self, request, queryset):
        for link in queryset:
            link.reopen()
        self.message_user(request, f'{queryset.count()} pair(s) back in the queue, each copy '
                                   f'as it was before the ruling.',
                          django_messages.SUCCESS)


@admin.register(Suggestion)
class SuggestionAdmin(LibraryAdmin):
    list_display = ('qasida', 'submitted_by', 'proposes', 'is_reviewed',
                    'is_approved', 'created_at')
    list_filter = ('is_reviewed', 'is_approved')
    search_fields = ('email', 'user__username', 'note', 'suggested_title',
                     'suggested_author', 'suggested_lyrics', 'suggested_tags')

    @admin.display(description='Proposes')
    def proposes(self, obj):
        """Which parts of the record this correction would change."""
        parts = [change['label'] for change in obj.changes()]
        if obj.suggested_tags:
            parts.append('Tags')
        return ', '.join(parts) or ('Report only' if obj.note else '—')
    list_select_related = ('qasida', 'user')
    autocomplete_fields = ('user',)

    @admin.display(description='From', ordering='user__username')
    def submitted_by(self, obj):
        """The account it came from, or the address an anonymous sender left."""
        if obj.user:
            return f'{obj.user.username} ({obj.user.email})' if obj.user.email else obj.user.username
        return obj.email or 'anonymous'
    actions = ['approve_suggestions', 'reject_suggestions']

    @admin.action(description="Approve and apply selected suggestions",
                  permissions=['change'])
    def approve_suggestions(self, request, queryset):
        applied = sum(1 for suggestion in queryset if suggestion.apply())
        self._report(request, applied, queryset.count(), 'approved and applied')

    @admin.action(description="Reject selected suggestions", permissions=['change'])
    def reject_suggestions(self, request, queryset):
        rejected = sum(1 for suggestion in queryset if suggestion.reject())
        self._report(request, rejected, queryset.count(), 'rejected')

    def _report(self, request, done, selected, verb):
        skipped = selected - done
        message = f"{done} suggestion(s) {verb}."
        if skipped:
            message += f" {skipped} had already been decided and were left alone."
        self.message_user(request, message)

@admin.register(SourceWebsite)
class SourceWebsiteAdmin(LibraryAdmin):
    list_display = ('name', 'url', 'parser_type', 'is_active', 'qasida_count')
    list_filter = ('is_active', 'parser_type')
    search_fields = ('name', 'url')

    def get_queryset(self, request):
        # Annotate once rather than counting per row.
        return super().get_queryset(request).annotate(_qasidas=Count('qasidas'))

    @admin.display(description='Qasidas', ordering='_qasidas')
    def qasida_count(self, obj):
        return obj._qasidas


class CollectionPartInline(admin.TabularInline):
    model = Qasida
    fk_name = 'collection'
    extra = 0
    fields = ('collection_position', 'title', 'review_state')
    readonly_fields = ('title',)
    ordering = ('collection_position',)
    can_delete = False
    verbose_name = 'part'
    verbose_name_plural = 'parts, in reading order'
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        # Parts are attached from the qasida side, not created here.
        return False


@admin.register(Collection)
class CollectionAdmin(LibraryAdmin):
    list_display = ('name', 'native_name', 'part_count')
    search_fields = ('name', 'native_name')
    prepopulated_fields = {'slug': ('name',)}
    inlines = [CollectionPartInline]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_parts=Count('parts'))

    @admin.display(description='Parts', ordering='_parts')
    def part_count(self, obj):
        return obj._parts


class ReaderProfileInline(admin.StackedInline):
    """A reader's layout preferences, alongside their account."""
    model = ReaderProfile
    can_delete = False
    verbose_name_plural = 'reading preferences'
    extra = 0


# django.contrib.auth registers the user model when its admin module loads,
# which happens before this one because it is listed earlier in INSTALLED_APPS.
# Guarded anyway: a code path that imports this module without that autodiscover
# would otherwise raise on import and take the whole admin with it.
try:
    admin.site.unregister(get_user_model())
except admin.sites.NotRegistered:
    pass


@admin.register(get_user_model())
class UserAdmin(DjangoUserAdmin):
    """
    Managing the people who use the site.

    Django's own user admin is kept underneath - it is what makes setting a
    password, the permission widgets and the "add user" flow work correctly -
    with the columns and filters an editor of this library actually wants:
    who is active, who joined when, and how much each account holds.

    What an account holds is deliberately shown as counts. An editor has no
    business reading an individual's saved list or reading history, and there
    is no admin page here that lets them: which works are popular is on the
    qasida list instead, as a total.
    """

    list_display = ('username', 'email', 'is_active', 'is_staff', 'is_superuser',
                    'saved_count', 'corrections_count', 'date_joined', 'last_login')
    list_filter = ('is_active', 'is_staff', 'is_superuser', 'date_joined', 'groups')
    search_fields = ('username', 'email', 'first_name', 'last_name')
    ordering = ('-date_joined',)
    list_per_page = LibraryAdmin.list_per_page
    change_list_template = LibraryAdmin.change_list_template
    inlines = [ReaderProfileInline]
    actions = ['activate_accounts', 'deactivate_accounts']

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _saves=Count('favourites', distinct=True),
            _corrections=Count('suggestions', distinct=True),
        )

    @admin.display(description='Saved', ordering='_saves')
    def saved_count(self, obj):
        return obj._saves

    @admin.display(description='Corrections', ordering='_corrections')
    def corrections_count(self, obj):
        return obj._corrections

    def get_readonly_fields(self, request, obj=None):
        """
        Only a superuser may hand out staff or superuser status.

        Without this any staff member with permission to change users could
        promote themselves, which makes every other permission in the admin
        decorative.
        """
        readonly = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:
            readonly += ['is_superuser', 'is_staff', 'user_permissions', 'groups']
        return readonly

    def has_change_permission(self, request, obj=None):
        # A non-superuser cannot edit a superuser's account at all.
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return super().has_delete_permission(request, obj)

    @admin.action(description="Let these accounts sign in again", permissions=['change'])
    def activate_accounts(self, request, queryset):
        count = queryset.update(is_active=True)
        self.message_user(request, f"{count} account(s) can sign in again.")

    @admin.action(description="Suspend these accounts (they keep everything)", permissions=['change'])
    def deactivate_accounts(self, request, queryset):
        """
        Stop an account signing in without destroying what it holds.

        Suspending rather than deleting is the reversible move, and the
        account doing the suspending is left out so nobody can lock themselves
        out of the admin in one click.
        """
        queryset = queryset.exclude(pk=request.user.pk)
        if not request.user.is_superuser:
            queryset = queryset.exclude(is_superuser=True)
        count = queryset.update(is_active=False)
        self.message_user(
            request,
            f"{count} account(s) suspended. Their saved works are untouched and "
            f"come back if the account is activated again.")


@admin.register(Dedication)
class DedicationAdmin(LibraryAdmin):
    """
    The people qasidas are written in praise of.

    Registered in its own right because that is what puts the + button beside
    the dropdown on a qasida: an editor who needs a name that is not yet on
    the list adds it there and carries on, rather than abandoning the record
    they were editing.
    """

    list_display = ('name', 'native_name', 'qasida_count')
    search_fields = ('name', 'native_name')
    ordering = ('name',)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_works=Count('qasidas'))

    @admin.display(description='Qasidas', ordering='_works')
    def qasida_count(self, obj):
        return obj._works


@admin.register(Poet)
class PoetAdmin(LibraryAdmin):
    """
    The poets this library holds, and where to correct them.

    Registered in its own right for two reasons: it is what puts the + beside
    the dropdown on a qasida, so an editor meeting an unknown name adds it
    without abandoning the record they were editing; and it is the only place
    a misspelling can be fixed once rather than on every work that repeats it.
    """

    list_display = ('name', 'native_name', 'qasida_count')
    search_fields = ('name', 'native_name', 'notes')
    ordering = ('name',)
    list_per_page = 50

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_works=Count('qasidas'))

    @admin.display(description='Qasidas', ordering='_works')
    def qasida_count(self, obj):
        return obj._works


@admin.register(Contribution)
class ContributionAdmin(LibraryAdmin):
    """
    Qasidas readers have asked for, and qasidas readers have sent in.

    The day-to-day queue is the site's own inbox at /contributions/, which
    shows the verses beside the source and writes a reply to the sender in one
    press. This exists for what that page is not for: finding an old one,
    correcting a typed poet's name before publishing, and running a decision
    over a batch.
    """

    list_display = ('display_title', 'kind', 'status', 'from_whom', 'language',
                    'has_text', 'published_as', 'created_at')
    list_filter = ('status', 'kind', 'created_at')
    search_fields = ('title', 'native_title', 'poet_name', 'dedication_name',
                     'lyrics', 'note', 'source_note', 'user__username', 'user__email')
    list_select_related = ('user', 'published_as')
    autocomplete_fields = ('user',)
    readonly_fields = ('created_at', 'reviewed_at', 'reviewed_by')
    date_hierarchy = 'created_at'
    actions = ['publish_selected', 'accept_selected', 'decline_selected']
    fieldsets = (
        ('What it is', {'fields': ('kind', 'user', 'created_at')}),
        ('The work', {'fields': ('title', 'native_title', 'poet_name',
                                 'dedication_name', 'language')}),
        ('The text', {'fields': ('lyrics', 'transliteration', 'translation')}),
        ('Where it comes from', {'fields': ('source_url', 'source_note', 'note')}),
        ('Decision', {'fields': ('status', 'staff_note', 'published_as',
                                 'reviewed_at', 'reviewed_by')}),
    )

    @admin.display(description='From', ordering='user__username')
    def from_whom(self, obj):
        if not obj.user_id:
            return 'a deleted account'
        return f'{obj.user.username} ({obj.user.email})' if obj.user.email else obj.user.username

    @admin.display(description='Text', boolean=True)
    def has_text(self, obj):
        return bool(obj.lyrics)

    @admin.action(description="Create a record from each (leaves it awaiting review)", permissions=['change'])
    def publish_selected(self, request, queryset):
        """
        Turn the selected submissions into qasidas.

        Each new record lands in the review queue rather than on the site, for
        the same reason a crawled one does: nobody has read it yet. Anything
        without a text, or already published, is skipped rather than silently
        producing an empty record.
        """
        made, skipped = 0, 0
        for contribution in queryset:
            if contribution.publish(by=request.user) is None:
                skipped += 1
                continue
            notify.contribution_decided(contribution, request)
            made += 1
        self.message_user(
            request,
            f"Created {made} record(s), each awaiting review. "
            f"{skipped} had no text to make one from, or had already been decided.",
            level=django_messages.WARNING if skipped and not made else django_messages.INFO)

    @admin.action(description="Accept (without creating a record)", permissions=['change'])
    def accept_selected(self, request, queryset):
        self._decide_each(request, queryset, 'accept', 'Accepted')

    @admin.action(description="Decline", permissions=['change'])
    def decline_selected(self, request, queryset):
        self._decide_each(request, queryset, 'decline', 'Declined')

    def _decide_each(self, request, queryset, method, verb):
        """
        Decide each pending contribution, and only those.

        One already answered is skipped, so a batch that happens to include it
        neither overturns the decision nor emails its sender a second time.
        """
        done, skipped = 0, 0
        for contribution in queryset:
            if getattr(contribution, method)(by=request.user):
                notify.contribution_decided(contribution, request)
                done += 1
            else:
                skipped += 1
        message = f"{verb} {done}, and told each sender."
        if skipped:
            message += f" {skipped} had already been decided and were left alone."
        self.message_user(request, message)


@admin.register(ContactMessage)
class ContactMessageAdmin(LibraryAdmin):
    """
    What people wrote to the library.

    Stored as well as emailed, so this is the copy that survives a mail rule
    filing a message somewhere nobody looks. Read-only apart from the "dealt
    with" tick: nothing here is ours to edit, and a record of a message that
    has been altered is worth less than no record.
    """

    list_display = ('created_at', 'topic', 'name', 'email', 'opening', 'is_handled')
    list_filter = ('is_handled', 'topic', 'created_at')
    list_editable = ('is_handled',)
    search_fields = ('name', 'email', 'message')
    date_hierarchy = 'created_at'
    ordering = ('is_handled', '-created_at')
    readonly_fields = ('name', 'email', 'topic', 'message', 'user', 'created_at')
    actions = ['mark_handled']

    @admin.display(description='Message')
    def opening(self, obj):
        text = obj.message.strip().replace('\n', ' ')
        return f'{text[:90]}…' if len(text) > 90 else text

    def has_add_permission(self, request):
        # These arrive from the contact form; one typed in here would be a
        # message nobody sent.
        return False

    @admin.action(description="Mark as dealt with", permissions=['change'])
    def mark_handled(self, request, queryset):
        count = queryset.update(is_handled=True)
        self.message_user(request, f"{count} message(s) marked as dealt with.")


@admin.register(DeletedSource)
class DeletedSourceAdmin(admin.ModelAdmin):
    """Addresses the crawler skips. Delete an entry to let it be crawled again."""
    list_display = ('source_url', 'deleted_at')
    search_fields = ('source_url',)
