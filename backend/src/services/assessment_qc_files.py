"""Read facts from the files uploaded with an assessment, for Assessment QC.

DICOM: only the header is read (a byte range from GCS), never the pixel data.
Report: text from a PDF (pypdf) or an image (pytesseract), when those optional
libraries are installed. Anything that cannot be read yields None / "unreadable"
so the dependent check is not applicable instead of failing.
"""
import io
import logging
from typing import Dict, Optional, Tuple

from ..core.assessment_qc import FileFacts, ReportFacts, VIEW_SLOTS, REPORT_SLOT, parse_report_text

log = logging.getLogger(__name__)

HEADER_BYTES = (1 << 20, 16 << 20)     # first try 1 MB, then 16 MB
MAX_REPORT_BYTES = 25 << 20
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp")


def parse_gcs_url(url: str) -> Optional[Tuple[str, str]]:
    if not url or not url.startswith("gs://"):
        return None
    bucket, _, blob = url[5:].partition("/")
    return (bucket, blob) if bucket and blob else None


def _blob(url: str):
    from google.cloud import storage
    parsed = parse_gcs_url(url)
    if not parsed:
        return None
    return storage.Client().bucket(parsed[0]).blob(parsed[1])


def dicom_facts_from_bytes(data: bytes, file_name: str = "", size: Optional[int] = None, md5: Optional[str] = None) -> FileFacts:
    """Parse a DICOM header (pixel data is never decoded)."""
    import pydicom
    facts = FileFacts(file_name=file_name, size=size if size is not None else len(data), md5=md5)
    try:
        ds = pydicom.dcmread(io.BytesIO(data), stop_before_pixels=True)
    except Exception:
        facts.readable = False
        return facts
    facts.readable = True
    lat = str(getattr(ds, "ImageLaterality", "") or getattr(ds, "Laterality", "") or "").strip().upper()
    facts.laterality = lat if lat in ("L", "R") else None
    view = str(getattr(ds, "ViewPosition", "") or "").strip().upper()
    facts.view = view if view in ("CC", "MLO") else None
    facts.sop_uid = str(getattr(ds, "SOPInstanceUID", "") or "") or None
    facts.patient_id = str(getattr(ds, "PatientID", "") or "").strip() or None
    facts.study_uid = str(getattr(ds, "StudyInstanceUID", "") or "") or None
    return facts


def read_view_facts(storage_url: str, file_name: str) -> Optional[FileFacts]:
    blob = _blob(storage_url)
    if blob is None:
        return None
    blob.reload()
    size = blob.size or 0
    if size == 0:
        return FileFacts(file_name=file_name, size=0, readable=False, md5=blob.md5_hash)
    facts = None
    for limit in HEADER_BYTES:
        data = blob.download_as_bytes(start=0, end=min(limit, size) - 1)
        facts = dicom_facts_from_bytes(data, file_name, size, blob.md5_hash)
        if facts.readable or limit >= size:
            break
    return facts


def extract_report_text(data: bytes, file_name: str) -> Optional[str]:
    name = (file_name or "").lower()
    try:
        if name.endswith(".pdf"):
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            return "\n".join((page.extract_text() or "") for page in reader.pages)
        if name.endswith(IMAGE_EXTENSIONS):
            import pytesseract
            from PIL import Image
            return pytesseract.image_to_string(Image.open(io.BytesIO(data)))
        if name.endswith(".txt"):
            return data.decode("utf-8", errors="ignore")
    except ImportError:
        log.info("assessment QC: optional report reader not installed for %s", name)
    except Exception as exc:
        log.warning("assessment QC: could not read report %s: %s", file_name, exc)
    return None


def read_report_facts(storage_url: str, file_name: str) -> Optional[ReportFacts]:
    blob = _blob(storage_url)
    if blob is None:
        return None
    blob.reload()
    if not blob.size or blob.size > MAX_REPORT_BYTES:
        return ReportFacts(readable=False)
    return parse_report_text(extract_report_text(blob.download_as_bytes(), file_name))


def collect(attachments: Dict[str, Tuple[str, str]]):
    """attachments: file_type -> (storage_url, file_name). Returns (file_facts, report_facts)."""
    file_facts: Dict[str, FileFacts] = {}
    for slot in VIEW_SLOTS:
        if slot in attachments:
            try:
                f = read_view_facts(*attachments[slot])
                if f is not None:
                    file_facts[slot] = f
            except Exception as exc:
                log.warning("assessment QC: could not inspect %s: %s", slot, exc)
    report = None
    if REPORT_SLOT in attachments:
        try:
            report = read_report_facts(*attachments[REPORT_SLOT])
        except Exception as exc:
            log.warning("assessment QC: could not inspect report: %s", exc)
    return (file_facts or None), report
