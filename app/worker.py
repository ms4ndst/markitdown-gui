"""Background worker that converts files to Markdown using MarkItDown."""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

from markitdown import MarkItDown

from .gdrive import DriveEntry

# Standalone image formats the built-in ImageConverter can send to a vision
# model. Kept in sync with markitdown's ImageConverter.ACCEPTED_FILE_EXTENSIONS
# — bmp/tiff/gif are accepted as *inputs* by the GUI but the converter can't
# hand them to the LLM, so they're deliberately excluded here.
TRANSCRIBABLE_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}

# Prompt that turns the LLM-vision path from "describe this image" into a
# verbatim text transcription. Without it MarkItDown's default is
# "Write a detailed caption for this image." which paraphrases instead of
# extracting the text.
IMAGE_TRANSCRIPTION_PROMPT = (
    "Transcribe all text in this image verbatim into clean, well-structured "
    "Markdown. Preserve the reading order and the document structure: use "
    "headings, lists, tables, and bold/italic emphasis where the original "
    "uses them. Do not describe the image, add commentary, or wrap the output "
    "in a code fence — output only the transcribed content as Markdown."
)

# MarkItDown's PPTX converter writes each picture as ``![alt](<shape>.jpg)``,
# a filename made up from the shape name (``Google Shape;64;p1`` ->
# ``GoogleShape64p1.jpg``) that is never written anywhere — every such link
# is broken. With ``keep_data_uris`` it inlines the real bytes instead; any
# made-up reference left after image handling is removed.
_PPTX_PLACEHOLDER_IMAGE_RE = re.compile(r"^!\[[^\]\n]*\]\(\w+\.jpg\)[ \t]*\n?", re.MULTILINE)


@dataclass
class ConversionItem:
    source: Path
    destination: Path
    is_scanned: bool = False  # set by the GUI's scan detector for PDFs
    # Per-file override of the worker-wide ``generate_index`` flag, so the
    # sidecar index can be switched on or off folder by folder. None = use
    # the worker-wide setting.
    generate_index: bool | None = None
    # Set for files that live in Google Drive: the worker downloads (or
    # exports) them into a staging folder just before converting, and
    # ``source`` is replaced with the staged copy.
    drive: DriveEntry | None = None

    def label(self) -> str:
        return self.drive.display() if self.drive else str(self.source)

    def title(self) -> str:
        """The document's name, for a heading: the Drive title, or the
        local file name without its extension."""
        if self.drive is None:
            return self.source.stem
        name = self.drive.name
        return name if self.drive.is_google_native else Path(name).stem


@dataclass
class OcrConfig:
    """Configuration for the optional LLM-vision OCR plugin."""
    enabled: bool = False
    model: str = "gpt-4o"
    api_key: str = ""
    base_url: str = ""  # blank → OpenAI default; set for Azure / LM Studio / Ollama


class ConversionWorker(QObject):
    progress = Signal(int, int, str)         # done_count, total, current_filename
    file_done = Signal(str, str)             # source_path, destination_path
    file_failed = Signal(str, str)           # source_path, error_message
    log = Signal(str)                        # log line
    finished = Signal(int, int)              # success_count, failure_count

    def __init__(
        self,
        items: list[ConversionItem],
        overwrite: bool,
        detect_pdf_tables: bool = False,
        generate_index: bool = False,
        embed_pdf_images: bool = False,
        extract_pdf_images: bool = False,
        strip_pdf_page_numbers: bool = False,
        strip_pdf_headers_footers: bool = False,
        normalize_headings: bool = False,
        ocr: OcrConfig | None = None,
    ) -> None:
        super().__init__()
        self._items = items
        self._overwrite = overwrite
        self._detect_pdf_tables = detect_pdf_tables
        self._generate_index = generate_index
        self._embed_pdf_images = embed_pdf_images
        self._extract_pdf_images = extract_pdf_images
        self._strip_pdf_page_numbers = strip_pdf_page_numbers
        self._strip_pdf_headers_footers = strip_pdf_headers_footers
        self._normalize_headings = normalize_headings
        self._ocr = ocr or OcrConfig()
        self._cancelled = False
        self._drive_service = None
        self._drive_creds = None
        # Drive file ID -> output .md, for rewriting links between Docs.
        self._drive_targets = {
            item.drive.file_id: item.destination
            for item in items if item.drive is not None
        }

    def cancel(self) -> None:
        self._cancelled = True

    def _build_text_markitdown(self) -> MarkItDown:
        """Build the standard MarkItDown used for non-scanned files."""
        md = MarkItDown()
        # Keeps mixed bold/italic valid Markdown and, with heading
        # normalisation on, maps Word's Title style to the H1 (see
        # docx_converter).
        from .docx_converter import CleanDocxConverter

        md.register_converter(
            CleanDocxConverter(map_title=self._normalize_headings), priority=-1.0
        )
        if self._detect_pdf_tables:
            from .pdf_table_converter import PdfPlumberTableConverter

            # When the user wants images placed at their original position
            # in the PDF, the converter emits a placeholder at every image's
            # on-page y so the post-processor can swap each one for a real
            # link / base64 URI. Without this flag the converter behaves as
            # before and images would still drop to an appendix.
            inline_images = self._embed_pdf_images or self._extract_pdf_images
            md.register_converter(
                PdfPlumberTableConverter(inline_images=inline_images),
                priority=-1.0,
            )
        return md

    def _build_llm_client(self):
        """Build the OpenAI-compatible client shared by the PDF-OCR plugin and
        the standalone-image transcription path."""
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise RuntimeError(
                "OCR requires the 'openai' package. Install with "
                "`pip install openai markitdown-ocr`."
            ) from exc

        client_kwargs = {}
        if self._ocr.api_key:
            client_kwargs["api_key"] = self._ocr.api_key
        if self._ocr.base_url:
            client_kwargs["base_url"] = self._ocr.base_url
            # Local endpoints (LM Studio, Ollama) ignore the key but the
            # OpenAI client still requires the field to be set.
            client_kwargs.setdefault("api_key", "not-needed")
        return OpenAI(**client_kwargs)

    def _build_ocr_markitdown(self) -> MarkItDown:
        """Build a MarkItDown with the LLM-vision OCR plugin registered."""
        md = MarkItDown(
            enable_plugins=True,
            llm_client=self._build_llm_client(),
            llm_model=self._ocr.model,
        )
        self._verify_ocr_plugin_loaded(md)
        return md

    def _build_image_markitdown(self) -> MarkItDown:
        """Build a MarkItDown that transcribes standalone image files via a
        vision model. A custom converter (registered ahead of the built-in
        ImageConverter) returns only the transcription — no EXIF block, no
        '# Description:' heading — so the output is clean Markdown."""
        from .image_transcription_converter import ImageTranscriptionConverter

        md = MarkItDown(
            llm_client=self._build_llm_client(),
            llm_model=self._ocr.model,
            llm_prompt=IMAGE_TRANSCRIPTION_PROMPT,
        )
        md.register_converter(ImageTranscriptionConverter(), priority=-1.0)
        return md

    @staticmethod
    def _is_transcribable_image(item: ConversionItem) -> bool:
        return item.source.suffix.lower() in TRANSCRIBABLE_IMAGE_EXTENSIONS

    def _build_converters(
        self,
    ) -> tuple[MarkItDown, MarkItDown | None, MarkItDown | None]:
        """Return ``(text_md, ocr_md, image_md)``.

        ``ocr_md`` handles scanned PDFs and is ``None`` when OCR is off or no
        scanned PDFs are queued. ``image_md`` transcribes standalone image
        files and is ``None`` when OCR is off or no images are queued. Both
        LLM paths are gated only by the single OCR toggle."""
        text_md = self._build_text_markitdown()

        if not self._ocr.enabled:
            return text_md, None, None

        needs_ocr = any(
            item.is_scanned
            or (item.drive is not None and item.source.suffix.lower() == ".pdf")
            for item in self._items
        )
        needs_image = any(self._is_transcribable_image(i) for i in self._items)

        if not needs_ocr and not needs_image:
            self.log.emit(
                "OCR enabled but no scanned PDFs or image files in the queue "
                "— using the fast text converter for every file."
            )
            return text_md, None, None

        endpoint = (
            f", endpoint={self._ocr.base_url}" if self._ocr.base_url else ""
        )
        ocr_md = None
        if needs_ocr:
            ocr_md = self._build_ocr_markitdown()
            self.log.emit(
                f"OCR enabled for scanned PDFs — model={self._ocr.model}"
                + endpoint
            )
        image_md = None
        if needs_image:
            image_md = self._build_image_markitdown()
            self.log.emit(
                f"Image transcription enabled — model={self._ocr.model}"
                + endpoint
            )
        return text_md, ocr_md, image_md

    def _pick_converter(
        self,
        item: ConversionItem,
        text_md: MarkItDown,
        ocr_md: MarkItDown | None,
        image_md: MarkItDown | None,
    ) -> tuple[MarkItDown, str]:
        if image_md is not None and self._is_transcribable_image(item):
            return image_md, "IMAGE-OCR"
        if ocr_md is not None and item.is_scanned:
            return ocr_md, "OCR"
        return text_md, "text"

    def _verify_ocr_plugin_loaded(self, md: MarkItDown) -> None:
        """Fail loudly if the OCR plugin isn't installed / discoverable."""
        names = [type(c.converter).__name__ for c in md._converters]
        if not any("OCR" in n for n in names):
            raise RuntimeError(
                "OCR was requested but markitdown-ocr is not installed or its "
                "entry-point isn't discoverable. Install it with "
                "`pip install markitdown-ocr`. Registered converters: "
                + ", ".join(sorted(set(names)))
            )

    def _index_enabled(self, item: ConversionItem) -> bool:
        if item.generate_index is None:
            return self._generate_index
        return item.generate_index

    def _prepare_drive(self, staging: Path) -> None:
        """Connect to Drive and point each Drive item at its staging path.

        Nothing is downloaded yet — that happens per file in the main loop,
        so a cancel stops the downloads too. Setting ``source`` up front
        gives every item the right extension, which the converter routing
        (images, scanned PDFs) keys on.
        """
        drive_items = [i for i in self._items if i.drive is not None]
        if not drive_items:
            return
        from .gdrive import connect

        self._drive_service, self._drive_creds = connect()
        for item in drive_items:
            entry = item.drive
            item.source = staging / entry.rel_dir / (entry.stem + entry.extension)
        self.log.emit(f"{len(drive_items)} file(s) will be fetched from Google Drive.")

    def _fetch_drive_item(self, item: ConversionItem, ocr_md) -> None:
        from .gdrive import download_entry

        download_entry(self._drive_service, self._drive_creds, item.drive, item.source)
        # Drive PDFs couldn't be probed when queued; do it now so a scanned
        # one is still routed through OCR.
        if ocr_md is not None and item.source.suffix.lower() == ".pdf":
            from .scan_detector import is_scanned_pdf

            item.is_scanned = is_scanned_pdf(str(item.source))

    def run(self) -> None:
        # ``finished`` is emitted only after the staging folder is removed,
        # so the thread has no work left once the GUI hears about it.
        with tempfile.TemporaryDirectory(prefix="markitdown-gdrive-") as staging:
            success, failure = self._run(Path(staging))
        self.finished.emit(success, failure)

    def _run(self, staging: Path) -> tuple[int, int]:
        """Convert every item; returns ``(success_count, failure_count)``."""
        try:
            self._prepare_drive(staging)
            text_md, ocr_md, image_md = self._build_converters()
        except Exception as exc:
            self.log.emit("=" * 60)
            self.log.emit(f"! Failed to initialise converter: {exc}")
            self.log.emit("! No files were converted.")
            self.log.emit("=" * 60)
            return 0, len(self._items)

        # Pipe per-page OCR progress (emitted from inside the markitdown-ocr
        # plugin) into our log so the user sees what's happening during long
        # scanned-PDF conversions.
        progress_installed = False
        if ocr_md is not None:
            try:
                from markitdown_ocr import _pdf_converter_with_ocr as _ocr_mod
                _ocr_mod.set_progress_callback(self.log.emit)
                progress_installed = True
            except Exception:
                pass

        total = len(self._items)
        success = 0
        failure = 0

        if self._embed_pdf_images:
            self.log.emit(
                "Image handling: embed as base64 "
                "(PDF, DOCX, PPTX, XLSX, EPUB)."
            )
        elif self._extract_pdf_images:
            self.log.emit(
                "Image handling: extract to files in 'images/' subfolder "
                "(PDF, DOCX, PPTX, XLSX, EPUB)."
            )

        for index, item in enumerate(self._items):
            if self._cancelled:
                self.log.emit("Conversion cancelled by user.")
                break

            self.progress.emit(index, total, item.source.name)
            generate_index = self._index_enabled(item)

            try:
                if item.destination.exists() and not self._overwrite:
                    self.log.emit(f"Converting: {item.label()}")
                    raise FileExistsError(
                        f"{item.destination.name} already exists (overwrite disabled)"
                    )

                if item.drive is not None:
                    self._fetch_drive_item(item, ocr_md)

                md, route = self._pick_converter(item, text_md, ocr_md, image_md)
                self.log.emit(f"Converting [{route}]: {item.label()}")
                convert_kwargs = {}
                is_pptx = item.source.suffix.lower() == ".pptx"
                if is_pptx and (self._embed_pdf_images or self._extract_pdf_images):
                    # Real image bytes inline at each slide's position, so
                    # embed/extract can place them instead of appending all
                    # media at the end.
                    convert_kwargs["keep_data_uris"] = True
                result = md.convert(str(item.source), **convert_kwargs)
                text_content = result.text_content

                # Links between Google Docs point at docs.google.com; turn
                # the ones to Docs converted in this run into relative links
                # between the .md files, so the tree navigates offline.
                if self._drive_targets:
                    from .gdrive import rewrite_drive_links

                    text_content, relinked = rewrite_drive_links(
                        text_content, item.destination, self._drive_targets
                    )
                    if relinked:
                        self.log.emit(
                            f"  -> pointed {relinked} Drive link(s) at local .md files"
                        )

                images_md = ""
                if self._embed_pdf_images:
                    # PDF path: PdfPlumberTableConverter (when inline_images
                    # is on) has already dropped MDGUI_IMG placeholders at
                    # each image's on-page position — swap them for real
                    # base64 URIs so images sit where they appeared in the
                    # source. Returns 0 placements for non-PDF or when the
                    # table converter wasn't used; the legacy paths below
                    # then take over.
                    from .pdf_image_extractor import (
                        replace_pdf_image_placeholders_with_base64,
                    )

                    text_content, placed = (
                        replace_pdf_image_placeholders_with_base64(
                            text_content,
                            item.source,
                            log=self.log.emit,
                        )
                    )
                    if placed == 0:
                        # MarkItDown emits *truncated* `data:image/png;base64...`
                        # placeholders for .docx — the URI has no real bytes.
                        # Replace each placeholder with the actual base64
                        # pulled from the source document so the embedded
                        # images are real, not literal "...".
                        if "data:image/" in text_content:
                            from .pdf_image_extractor import (
                                rewrite_truncated_uris_to_base64,
                            )

                            text_content, _ = (
                                rewrite_truncated_uris_to_base64(
                                    text_content,
                                    item.source,
                                    log=self.log.emit,
                                )
                            )
                        else:
                            # Formats markitdown doesn't inline at all (PDF,
                            # most PPTX, all XLSX/EPUB) — extract from source.
                            from .pdf_image_extractor import (
                                extract_document_images_markdown,
                            )

                            images_md = extract_document_images_markdown(
                                item.source, log=self.log.emit
                            )
                elif self._extract_pdf_images:
                    # PDF path: same placeholder swap as embed mode, but
                    # writing PNGs to <md_dir>/images/ and emitting relative
                    # links. One file per unique xref; duplicate references
                    # across pages share it.
                    from .pdf_image_extractor import (
                        replace_pdf_image_placeholders_with_files,
                    )

                    text_content, placed = (
                        replace_pdf_image_placeholders_with_files(
                            text_content,
                            item.source,
                            item.destination,
                            log=self.log.emit,
                        )
                    )
                    if placed == 0:
                        # Rewrite every inline image (full base64 OR
                        # truncated placeholder) to a relative file link,
                        # writing the bytes to <md_dir>/images/. Handles
                        # .docx (truncated placeholders, bytes pulled from
                        # word/media) and any converter that emits real
                        # base64.
                        from .pdf_image_extractor import (
                            rewrite_inline_images_to_files,
                        )

                        text_content, rewritten = (
                            rewrite_inline_images_to_files(
                                text_content,
                                item.source,
                                item.destination,
                                log=self.log.emit,
                            )
                        )
                        # If nothing was inline (PDF without table
                        # detection, most PPTX, XLSX, EPUB), fall back to
                        # pulling images out of the source file directly
                        # and appending the section at the end.
                        if rewritten == 0:
                            from .pdf_image_extractor import (
                                extract_document_images_to_files,
                            )

                            images_md = extract_document_images_to_files(
                                item.source,
                                item.destination,
                                log=self.log.emit,
                            )
                if images_md:
                    text_content = (
                        text_content.rstrip() + "\n\n" + images_md + "\n"
                    )

                if is_pptx:
                    text_content, dropped = _PPTX_PLACEHOLDER_IMAGE_RE.subn(
                        "", text_content
                    )
                    if dropped:
                        self.log.emit(
                            f"  -> removed {dropped} slide image link(s) to "
                            "files MarkItDown never writes (enable an image "
                            "option to keep the images)"
                        )

                # Strip empty / image-only headings that mammoth leaves
                # behind in DOCX output — they lint as MD042 in any
                # markdown linter and break tables of contents.
                from .markdown_cleanup import (
                    apply_lint_fixes,
                    fix_reference_tables,
                    strip_empty_headings,
                    strip_headers_footers,
                    strip_page_numbers,
                    strip_table_of_contents,
                )

                text_content, removed_headings = strip_empty_headings(
                    text_content
                )
                if removed_headings:
                    self.log.emit(
                        f"  -> cleaned up {removed_headings} empty / "
                        "image-only heading(s)"
                    )

                # Running-header/footer strip is opt-in, PDF + DOCX. Real
                # Word header/footer XML parts (header1.xml, footer1.xml)
                # are never even in the markdown — mammoth (our .docx
                # converter) only reads word/document.xml and drops them —
                # but a banner typed directly into the body of every page
                # (common in DOCX exported from PDF) repeats identically
                # just like PDF page furniture, so the same frequency-based
                # pass catches it.
                #
                # For DOCX the bar is the page count Word recorded: a banner
                # typed onto every page repeats about once per page, while
                # body text that recurs a few times (``Parameters:``, the
                # same method description under several endpoints) must
                # stay. Without a page count the pass is skipped for DOCX.
                hf_min_repeats: int | None = None
                if self._strip_pdf_headers_footers:
                    suffix = item.source.suffix.lower()
                    if suffix == ".pdf":
                        hf_min_repeats = 3
                    elif suffix == ".docx":
                        from .docx_converter import docx_page_count

                        pages = docx_page_count(item.source)
                        if pages is None:
                            self.log.emit(
                                "  -> header/footer strip skipped: the DOCX "
                                "has no page count to compare repeats with"
                            )
                        else:
                            hf_min_repeats = max(3, pages // 2)
                if hf_min_repeats is not None:
                    text_content, removed_hf = strip_headers_footers(
                        text_content, min_repeats=hf_min_repeats
                    )
                    if removed_hf:
                        self.log.emit(
                            f"  -> removed {removed_hf} running header/footer "
                            "line(s)"
                        )

                # Page-number strip is opt-in and PDF-only — other formats
                # rarely carry raw page numbers as their own paragraphs and
                # we'd risk eating standalone numeric content.
                if (
                    self._strip_pdf_page_numbers
                    and item.source.suffix.lower() == ".pdf"
                ):
                    text_content, removed_pages = strip_page_numbers(
                        text_content
                    )
                    if removed_pages:
                        self.log.emit(
                            f"  -> stripped {removed_pages} page-number line(s)"
                        )

                # When a sidecar index is being generated, the document's own
                # table of contents is redundant navigation (and, from PDFs, a
                # block of dotted-leader lines that link nowhere), so strip it.
                # Runs before the lint pass so MD012/MD022 tidy the gap it
                # leaves, and before the index is built below so the same
                # cleaned text feeds both the main file and its index.
                # Only when the file is long enough to actually get an index —
                # a short document keeps its contents list, since nothing
                # replaces it.
                toc_removed = False
                if generate_index:
                    from .indexer import should_index

                    stripped, removed_toc = strip_table_of_contents(text_content)
                    if removed_toc and should_index(stripped):
                        text_content = stripped
                        toc_removed = True
                        self.log.emit(
                            f"  -> removed table of contents ({removed_toc} "
                            "line(s))"
                        )
                if not toc_removed:
                    from .markdown_cleanup import tidy_table_of_contents

                    text_content, tidied = tidy_table_of_contents(text_content)
                    if tidied:
                        self.log.emit(
                            f"  -> table of contents: {tidied} entr(y/ies) "
                            "as a link list"
                        )

                # API reference tables (Field | Datatype | Size | Comment):
                # name blank headers, canonicalise datatype casing, and
                # surface anything that still looks wrong — unknown
                # datatypes are usually typos in the source document.
                text_content, ref_fixes, ref_warnings = fix_reference_tables(
                    text_content
                )
                if ref_fixes:
                    self.log.emit(
                        f"  -> normalised {ref_fixes} reference table(s)"
                    )
                for warning in ref_warnings[:20]:
                    self.log.emit(f"  ! {warning}")
                if len(ref_warnings) > 20:
                    self.log.emit(
                        f"  ! ... and {len(ref_warnings) - 20} more table warning(s)"
                    )

                # Run the markdownlint auto-fix pass over the safely-fixable
                # rules (MD009/MD010/MD012/MD018/MD022/MD026/MD029/MD031/
                # MD032/MD034/MD047). Anything that needs human judgment
                # (MD025/MD041/MD042/MD045 etc.) is left for the downstream
                # linter to flag.
                text_content, lint_fixes = apply_lint_fixes(text_content)
                if lint_fixes:
                    summary = ", ".join(
                        f"{rule}:{n}" for rule, n in sorted(lint_fixes.items())
                    )
                    self.log.emit(f"  -> markdownlint auto-fixed {summary}")

                # After the lint pass, which can itself promote numbered
                # section titles to headings, so its levels are covered too.
                if self._normalize_headings:
                    from .markdown_cleanup import normalize_heading_structure

                    text_content, heading_fixes = normalize_heading_structure(
                        text_content, item.title()
                    )
                    if heading_fixes:
                        self.log.emit(
                            f"  -> normalised heading structure "
                            f"({heading_fixes} heading(s) changed)"
                        )

                item.destination.parent.mkdir(parents=True, exist_ok=True)
                item.destination.write_text(text_content, encoding="utf-8")

                success += 1
                self.file_done.emit(str(item.source), str(item.destination))
                char_count = len(text_content)
                self.log.emit(f"  -> {item.destination} ({char_count} chars)")
                if char_count < 50:
                    self.log.emit(
                        "  ! Warning: output is nearly empty. If this is a "
                        "scanned PDF or an image file, enable OCR and provide "
                        "a vision model + API key."
                    )

                if generate_index:
                    from .indexer import build_index, should_index

                    # Build from the written text (TOC-stripped, lint-fixed) so
                    # the index's line numbers match the main file and it never
                    # re-lists the contents page as false headings.
                    if should_index(text_content):
                        index_path = item.destination.with_suffix(".index.md")
                        index_path.write_text(
                            build_index(
                                text_content,
                                item.drive.name if item.drive else item.source.name,
                            ),
                            encoding="utf-8",
                        )
                        self.log.emit(f"  -> {index_path}")
            except Exception as exc:  # noqa: BLE001 - surface every error to the user
                failure += 1
                msg = f"{type(exc).__name__}: {exc}"
                self.file_failed.emit(str(item.source), msg)
                self.log.emit(f"  ! Failed: {msg}")

        if progress_installed:
            try:
                _ocr_mod.set_progress_callback(None)
            except Exception:
                pass

        self.progress.emit(total, total, "")
        return success, failure


# Every started thread and its worker, kept referenced until the thread has
# actually stopped. ``worker.finished`` reaches the GUI while the thread is
# still winding down; if the GUI's reference were the only one, dropping it
# then would let Python destroy a running QThread, which aborts the process
# ("QThread: Destroyed while thread is still running").
_running: dict[QThread, ConversionWorker] = {}


class _Reaper(QObject):
    """Releases finished threads on the GUI thread.

    ``QThread.finished`` is emitted from the worker thread just *before* it
    stops, so releasing there (or in a plain lambda, which runs on that same
    thread) is still too early. A slot on this main-thread object is queued
    instead; by the time it runs, ``wait()`` returns at once and the thread
    can be dropped safely.
    """

    def release(self) -> None:
        for thread in [t for t in _running if t.isFinished()]:
            thread.wait()
            _running.pop(thread, None)


_reaper: _Reaper | None = None


def run_in_thread(worker: ConversionWorker) -> QThread:
    """Move a worker onto a fresh QThread and start it. Returns the thread.

    Must be called from the GUI thread. The thread and worker are owned by
    Python and freed by :class:`_Reaper` once the thread has stopped — no
    ``deleteLater``, which could race the release.
    """
    global _reaper
    if _reaper is None:
        _reaper = _Reaper()
    thread = QThread()
    _running[thread] = worker
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    worker.finished.connect(thread.quit)
    thread.finished.connect(_reaper.release)
    thread.start()
    return thread


def running_thread_count() -> int:
    """How many worker threads are still tracked. For tests."""
    return len(_running)


def stop_threads(timeout_ms: int = 5000) -> bool:
    """Cancel every running worker and wait for its thread to stop.

    Called on window close: quitting while a thread runs aborts the process
    the same way. Workers check their cancel flag between files, so a file
    mid-conversion (a long OCR run) may outlast the timeout. Returns True
    if every thread stopped in time.
    """
    all_stopped = True
    for thread, worker in list(_running.items()):
        if not thread.isRunning():
            continue
        worker.cancel()
        thread.quit()
        if not thread.wait(timeout_ms):
            all_stopped = False
    return all_stopped
