import httpx
import pytest

from app.core.budget import PromptBudget, PromptBudgetExceeded
from app.core.llm import DeepSeekClient, MockLLM


def test_budget_counts_full_messages_metadata_and_output():
    budget = PromptBudget(context_limit=150, output_reserve=30)
    assert budget.fits('a', 'b')
    assert not budget.fits('a', 'b', history=[{'role': 'user', 'content': 'x' * 100}])
    assert not budget.fits('a', 'b', metadata={'label': '汉' * 40})
    with pytest.raises(PromptBudgetExceeded):
        budget.require('a', 'b', metadata={'label': '汉' * 40})


def test_real_client_rejects_oversized_payload_before_network():
    requests = []
    transport = httpx.MockTransport(lambda request: requests.append(request))
    client = DeepSeekClient(api_key='test', http_client=httpx.Client(transport=transport), budget=PromptBudget(context_limit=150, output_reserve=30))
    with pytest.raises(PromptBudgetExceeded):
        client.generate_json(module='A1', prompt_version='v', system_prompt='s', user_prompt='汉' * 200)
    assert requests == []


def test_mock_enforces_same_budget():
    client = MockLLM(budget=PromptBudget(context_limit=150, output_reserve=30))
    with pytest.raises(PromptBudgetExceeded):
        client.generate_json(module='A1', prompt_version='v', system_prompt='s', user_prompt='x' * 200)
    assert client.calls == []


def test_extractor_surfaces_budget_failure():
    from app.core.schemas import ParsedBlock, SectionChunk
    from app.modules.extractor import extract_knowledge_points
    block = ParsedBlock(document_id='d', page=1, block_id='b', section_path='s', raw_text='汉' * 200, norm_text='汉' * 200)
    chunk = SectionChunk(document_id='d', section_path='s', pages=[1], blocks=[block])
    with pytest.raises(PromptBudgetExceeded):
        extract_knowledge_points([chunk], course_id='c', class_id='c', llm=MockLLM(budget=PromptBudget(context_limit=500, output_reserve=30)), locator=None)


def test_slices_cover_raw_text_and_preserve_late_anchor():
    from app.core.anchors import DefaultAnchorLocator
    from app.core.schemas import ParsedBlock, SectionChunk
    from app.modules.extractor import _budget_chunks, _ground_items
    from app.parsers.normalize import normalize_with_map
    raw = 'a' * 3500 + 'unique quotation at the end'
    norm, mapping = normalize_with_map(raw)
    block = ParsedBlock(document_id='d', page=7, block_id='b', section_path='s', raw_text=raw, norm_text=norm, index_map=mapping)
    chunk = SectionChunk(document_id='d', section_path='s', pages=[7], blocks=[block])
    client = MockLLM()
    parts = _budget_chunks(chunk, client, '')
    assert len(parts) > 1
    assert all(len(p.blocks[0].raw_text) <= 1800 for p in parts)
    rebuilt = ''.join(p.blocks[0].raw_text[max(0, (parts[i-1].blocks[0].raw_start + len(parts[i-1].blocks[0].raw_text) - p.blocks[0].raw_start)) if i else 0:] for i, p in enumerate(parts))
    assert rebuilt == raw
    grounded, missed = _ground_items([{'title': 't', 'summary': 's', 'quote': 'unique quotation at the end'}], parts[-1], DefaultAnchorLocator())
    assert not missed
    anchor = grounded[0].anchor
    assert (anchor.page, anchor.block_id, anchor.start, anchor.end) == (7, 'b', 3500, len(raw))


def test_whitespace_forces_budget_resplit():
    from app.core.schemas import ParsedBlock, SectionChunk
    from app.modules.extractor import _budget_chunks, _build_extract_prompts
    from app.core.budget import fits_request
    raw = 'a' + ' ' * 1700 + 'b'
    block = ParsedBlock(document_id='d', page=1, block_id='b', raw_text=raw, norm_text='a b')
    chunk = SectionChunk(document_id='d', section_path='s', pages=[1], blocks=[block])
    client = MockLLM(budget=PromptBudget(context_limit=1800, output_reserve=100))
    parts = _budget_chunks(chunk, client, '')
    assert len(parts) > 1
    assert all(fits_request(client, *_build_extract_prompts(p, '')) for p in parts)


def test_repeated_quote_uses_slice_position():
    from app.core.anchors import DefaultAnchorLocator
    from app.core.schemas import ParsedBlock, SectionChunk
    from app.modules.extractor import _budget_chunks, _ground_items
    from app.parsers.normalize import normalize_with_map
    quote = 'repeated quotation'
    raw = quote + 'x' * 4000 + quote
    norm, mapping = normalize_with_map(raw)
    block = ParsedBlock(document_id='d', page=7, block_id='b', raw_text=raw, norm_text=norm, index_map=mapping)
    chunk = SectionChunk(document_id='d', section_path='s', pages=[7], blocks=[block])
    parts = _budget_chunks(chunk, MockLLM(), '')
    grounded, _ = _ground_items([{'title': 't', 'summary': 's', 'quote': quote}], parts[-1], DefaultAnchorLocator())
    assert grounded[0].anchor.start == len(raw) - len(quote)
    assert grounded[0].anchor.end == len(raw)


def test_decisions_record_candidate_outcomes_without_content():
    from app.core.anchors import DefaultAnchorLocator
    from app.core.schemas import ParsedBlock, SectionChunk
    from app.modules.extractor import extract_knowledge_points
    raw = 'secret original content'
    block = ParsedBlock(document_id='d', page=1, block_id='b', raw_text=raw, norm_text=raw)
    chunk = SectionChunk(document_id='d', section_path='s', pages=[1], blocks=[block])
    client = MockLLM(responses={'A1': {'items': [{'title': 'private title', 'summary': 'private summary', 'quote': raw}, {'title': '', 'summary': '', 'quote': 'bad'}]}})
    _, metrics = extract_knowledge_points([chunk], course_id='c', class_id='c', llm=client, locator=DefaultAnchorLocator(), max_workers=1)
    assert all(item['section'] == 1 for item in metrics.candidate_decisions)
    assert [{k:v for k,v in item.items() if k != 'section'} for item in metrics.candidate_decisions] == [
        {'blocks': ['b'], 'round': 1, 'candidate_index': 1, 'match': 'exact', 'reason': None},
        {'blocks': ['b'], 'round': 1, 'candidate_index': 2, 'match': None, 'reason': 'missing_title_or_summary'},
    ]
    assert 'secret' not in str(metrics.candidate_decisions)


@pytest.mark.parametrize("raw", [
    "汉" * 12000, "a" * 1800, "a" * 1801,
    "示例x₂ = (α+β) / 3.14 " * 210,
    "甲" * 1790 + "只有验证集保持独立，才可以估计模型的泛化能力。" + "乙" * 400,
])
def test_full_extraction_boundaries(raw):
    from app.core.anchors import DefaultAnchorLocator
    from app.core.budget import fits_request
    from app.core.schemas import ParsedBlock, SectionChunk
    from app.modules.extractor import _budget_chunks, extract_knowledge_points
    from app.parsers.normalize import normalize_with_map

    norm, mapping = normalize_with_map(raw)
    block = ParsedBlock(document_id="d", page=7, block_id="b", raw_text=raw,
                        norm_text=norm, index_map=mapping)
    chunk = SectionChunk(document_id="d", section_path="s", pages=[7], blocks=[block])
    client = MockLLM(responses={"A1": {"items": []}})
    parts = _budget_chunks(chunk, client, "课程")
    extract_knowledge_points([chunk], course_id="c", class_id="cls", llm=client,
                             locator=DefaultAnchorLocator(), max_workers=1, course_name="课程")
    assert len(parts) == len(client.calls)
    assert (len(parts) == 1) == (len(raw) <= 1800)
    end = 0
    for part, call in zip(parts, client.calls):
        item = part.blocks[0]
        assert 0 < len(item.raw_text) <= 1800 and item.raw_start <= end
        end = item.raw_start + len(item.raw_text)
        assert raw[item.raw_start:end] == item.raw_text
        assert item.raw_text in call["user_prompt"]
        assert fits_request(client, call["system_prompt"], call["user_prompt"])
    assert end == len(raw)
    if "验证集" in raw:
        assert any("只有验证集保持独立，才可以估计模型的泛化能力。" in call["user_prompt"]
                   for call in client.calls)
