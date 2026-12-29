import subprocess
from types import SimpleNamespace

from app.parsers import pdf


class Page:
    width = height = 100
    def __init__(self, text=''):
        self.text = text
        self.images = [] if text else [object()]
    def extract_words(self, **kwargs):
        return ([dict(text=self.text, top=30, bottom=40, x0=10, x1=90, size=12)]
                if self.text else [])


def setup_pages(monkeypatch, pages):
    class Document:
        def __enter__(self): return SimpleNamespace(pages=pages)
        def __exit__(self, *args): pass
    monkeypatch.setattr(pdf.pdfplumber, 'open', lambda _: Document())
    monkeypatch.setenv('COURSEWARE_OCR_BIN', 'ocr')


def test_text_layer_and_mixed_failure(monkeypatch):
    setup_pages(monkeypatch, [Page('A useful text layer here'), Page(), Page()])
    def ocr(page, binary):
        if page is pages[1]: return 'Recognized useful text here'
        raise FileNotFoundError('missing')
    pages = [Page('A useful text layer here'), Page(), Page()]
    setup_pages(monkeypatch, pages)
    monkeypatch.setattr(pdf, '_ocr_page', ocr)
    blocks, report = pdf.parse_pdf_blocks('fake', 'doc')
    assert [b.page for b in blocks] == [1, 2]
    assert report.needs_ocr_pages == [3]
    assert any('第3页' in warning and 'OCR' in warning for warning in report.warnings)


def test_consecutive_failures_stop_at_three(monkeypatch):
    setup_pages(monkeypatch, [Page() for _ in range(30)])
    calls = []
    def ocr(page, binary):
        calls.append(page)
        raise subprocess.TimeoutExpired(binary, 30)
    monkeypatch.setattr(pdf, '_ocr_page', ocr)
    blocks, report = pdf.parse_pdf_blocks('fake', 'doc')
    assert len(calls) == 3
    assert not blocks and report.needs_ocr_pages == list(range(1, 31))
    assert any('第4页' in warning for warning in report.warnings)


def test_pixel_limit_before_render(monkeypatch):
    monkeypatch.setenv('COURSEWARE_OCR_MAX_PIXELS', '10000')
    dimensions = []
    class Image:
        def save(self, buf, format): pass
    class RenderPage(Page):
        width = height = 1000
        def to_image(self, resolution):
            dimensions.append(resolution)
            return SimpleNamespace(original=Image())
    class Process:
        returncode = 0
        def communicate(self, input=None, timeout=None): return b'valid text output', b''
    monkeypatch.setattr(pdf.subprocess, 'Popen', lambda *args, **kw: Process())
    pdf._ocr_page(RenderPage(), 'ocr')
    assert (1000 * dimensions[0] / 72) ** 2 <= 10000


def test_budget_exhaustion_and_queue_progress(monkeypatch):
    from app.worker.runner import BuildJobTask, CourseBuildWorker, InMemoryBuildJobStore
    pages = [Page() for _ in range(5)]
    setup_pages(monkeypatch, pages)
    monkeypatch.setenv('COURSEWARE_OCR_TOTAL_SECONDS', '5')
    clock = [0.0]
    monkeypatch.setattr(pdf.time, 'monotonic', lambda: clock[0])
    calls = []
    def timeout(page, binary):
        calls.append(page)
        clock[0] += 5
        raise subprocess.TimeoutExpired(binary, 5)
    monkeypatch.setattr(pdf, '_ocr_page', timeout)
    store = InMemoryBuildJobStore()
    for job_id, file_type in [('scan', 'pdf'), ('next', 'pptx')]:
        store.enqueue(BuildJobTask(job_id=job_id, document_id=job_id, class_id='c', course_id='c', file_path='', file_type=file_type))
    worker = CourseBuildWorker(store=store, llm=None, author=None)
    completed = []
    def process(task):
        if task.file_type == 'pdf':
            _, report = pdf.parse_pdf_blocks('fake', task.document_id)
            assert report.needs_ocr_pages == list(range(1, 6))
        completed.append(task.job_id)
        store.update_job_progress(task.job_id, status='failed', progress_stage='failed', run_token=task.run_token)
    monkeypatch.setattr(worker, 'process_task', process)
    assert worker.run_once() and worker.run_once()
    assert completed == ['scan', 'next'] and len(calls) == 1


def test_cancel_stops_new_ocr(monkeypatch):
    setup_pages(monkeypatch, [Page(), Page()])
    calls = []
    def ocr(page, binary):
        calls.append(page)
        return 'sufficient recognized text'
    monkeypatch.setattr(pdf, '_ocr_page', ocr)
    blocks, report = pdf.parse_pdf_blocks('fake', 'doc', cancelled=lambda: bool(calls))
    assert [b.page for b in blocks] == [1]
    assert report.needs_ocr_pages == [2]
    assert any('取消' in w for w in report.warnings)


def test_running_process_is_killed_and_reaped_on_cancel_and_timeout(monkeypatch):
    import pytest
    class Image:
        def save(self, buf, format): buf.write(b'png')
    class RenderPage(Page):
        def to_image(self, resolution): return SimpleNamespace(original=Image())
    processes = []
    class Process:
        args = ['ocr']
        returncode = None
        killed = reaped = False
        def communicate(self, input=None, timeout=None):
            if self.killed:
                self.reaped = True
                return b'', b''
            raise subprocess.TimeoutExpired(self.args, timeout)
        def kill(self): self.killed = True
    def start(*args, **kwargs):
        proc = Process()
        processes.append(proc)
        return proc
    monkeypatch.setattr(pdf.subprocess, 'Popen', start)
    checks = iter([False, True])
    token = pdf._OCR_CANCELLED.set(lambda: next(checks))
    try:
        with pytest.raises(InterruptedError): pdf._ocr_page(RenderPage(), 'ocr')
    finally:
        pdf._OCR_CANCELLED.reset(token)
    assert processes[-1].killed and processes[-1].reaped
    times = iter([0, 0, 31])
    monkeypatch.setattr(pdf.time, 'monotonic', lambda: next(times))
    with pytest.raises(subprocess.TimeoutExpired): pdf._ocr_page(RenderPage(), 'ocr')
    assert processes[-1].killed and processes[-1].reaped


def test_real_worker_continues_to_pptx_after_ocr_timeout(monkeypatch, tmp_path, kp, question):
    from pptx import Presentation
    from pptx.util import Inches
    from app.worker.runner import BuildJobTask, CourseBuildWorker, InMemoryBuildJobStore
    from app.core.schemas import ExtractionMetrics
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(7), Inches(2)).text_frame.text = 'A normal course presentation contains sufficient content for parsing.'
    pptx_path = tmp_path / 'course.pptx'
    presentation.save(pptx_path)
    setup_pages(monkeypatch, [Page() for _ in range(5)])
    monkeypatch.setenv('COURSEWARE_OCR_TOTAL_SECONDS', '5')
    clock = [0.0]
    monkeypatch.setattr(pdf.time, 'monotonic', lambda: clock[0])
    calls = []
    def timeout(page, binary):
        calls.append(page)
        clock[0] += 5
        raise subprocess.TimeoutExpired(binary, 5)
    monkeypatch.setattr(pdf, '_ocr_page', timeout)
    class Extractor:
        def extract_knowledge_points(self, chunks, **kwargs):
            return [kp], ExtractionMetrics(document_id='ppt')
    class Author:
        def generate_questions_for_kp(self, *args, **kwargs): return [question]
    store = InMemoryBuildJobStore()
    for job_id, typ, path in [('scan', 'pdf', 'fake'), ('ppt', 'pptx', str(pptx_path))]:
        store.enqueue(BuildJobTask(job_id=job_id, document_id=job_id, class_id='c', course_id='c', file_path=path, file_type=typ))
    worker = CourseBuildWorker(store=store, llm=None, extractor=Extractor(), author=Author())
    assert worker.run_once() and store.jobs['scan'].status == 'failed'
    assert worker.run_once() and store.jobs['ppt'].status == 'succeeded'
    assert len(calls) == 1 and store.blocks_by_doc['ppt']


def test_sufficient_text_never_starts_ocr(monkeypatch):
    setup_pages(monkeypatch, [Page("First page text layer"), Page("Second page text layer")])
    calls = []
    monkeypatch.setattr(pdf, "_ocr_page", lambda *args: calls.append(args))
    blocks, report = pdf.parse_pdf_blocks("fake", "d")
    assert not calls and not report.needs_ocr_pages
    assert [block.page for block in blocks] == [1, 2]


def test_successful_pages_still_obey_page_limit(monkeypatch):
    setup_pages(monkeypatch, [Page(), Page(), Page()])
    monkeypatch.setenv("COURSEWARE_OCR_MAX_PAGES", "2")
    calls = []
    def recognize(*args):
        calls.append(args)
        return "enough recognized text"
    monkeypatch.setattr(pdf, "_ocr_page", recognize)
    blocks, report = pdf.parse_pdf_blocks("fake", "d")
    assert len(calls) == 2 and [b.page for b in blocks] == [1, 2]
    assert report.needs_ocr_pages == [3]
