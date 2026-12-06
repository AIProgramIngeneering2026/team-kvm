"""Parametrized unit tests of the core (P5, item 5.2).

Tables of cases instead of one function per case: the Job state machine,
Job.restore, ToolRegistry, Dispatcher outcomes, options validation,
text counting rules and DocumentReader format detection.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pymupdf
import pytest

from core.dispatcher import Dispatcher
from core.errors import (
    DuplicateToolError,
    InvalidJobTransitionError,
    UnknownOperationError,
)
from core.job import ALLOWED_TRANSITIONS, Job, JobStatus
from core.registry import ToolRegistry
from core.tools.contract import (
    ErrorDetail,
    ToolError,
    ToolInput,
    ToolResult,
    validate_options,
)
from core.tools.document_reader import (
    DocumentReadError,
    LocalDocumentReader,
)
from core.tools.extract_text import ExtractTextTool
from core.tools.text_statistics import TextStatisticsTool

RESULT = {"text": "ok"}
ERROR = {"code": "DOCUMENT_CORRUPTED", "message": "bad", "details": []}


def make_job(**kwargs) -> Job:
    params = dict(
        operation="extract_text",
        document_ref="documents/a",
        filename="a.txt",
        media_type="text/plain",
    )
    params.update(kwargs)
    return Job(**params)


def job_in(status: JobStatus) -> Job:
    """Bring a new Job to ``status`` through the public API."""
    job = make_job()
    if status in (JobStatus.RUNNING, JobStatus.DONE, JobStatus.FAILED):
        job.start()
    if status == JobStatus.DONE:
        job.complete(RESULT)
    if status == JobStatus.FAILED:
        job.fail(ERROR)
    return job


ACTIONS = {
    "start": lambda job: job.start(),
    "complete": lambda job: job.complete(RESULT),
    "fail": lambda job: job.fail(ERROR),
}
ACTION_TARGET = {
    "start": JobStatus.RUNNING,
    "complete": JobStatus.DONE,
    "fail": JobStatus.FAILED,
}


# ---- Job: full transition matrix -------------------------------------------


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("status", list(JobStatus))
def test_transition_matrix(status, action):
    job = job_in(status)
    history_before = job.history
    updated_before = job.updated_at
    target = ACTION_TARGET[action]

    if target in ALLOWED_TRANSITIONS[status]:
        ACTIONS[action](job)
        assert job.status == target
        assert job.history == history_before + (target,)
        assert job.updated_at >= updated_before
    else:
        with pytest.raises(InvalidJobTransitionError) as exc_info:
            ACTIONS[action](job)
        assert exc_info.value.current_status == status.value
        assert exc_info.value.target_status == target.value
        assert job.status == status
        assert job.history == history_before
        assert job.updated_at == updated_before


@pytest.mark.parametrize(
    "result",
    [{}, [], "", 0, False, {"nested": {"a": [1, 2]}}, "текст"],
)
def test_complete_accepts_any_value_except_none(result):
    job = job_in(JobStatus.RUNNING)

    job.complete(result)

    assert job.status == JobStatus.DONE
    assert job.result == result


@pytest.mark.parametrize("method", ["complete", "fail"])
def test_none_is_rejected_and_state_is_kept(method):
    job = job_in(JobStatus.RUNNING)

    with pytest.raises(ValueError):
        getattr(job, method)(None)

    assert job.status == JobStatus.RUNNING
    assert job.history == (JobStatus.CREATED, JobStatus.RUNNING)
    assert job.result is None and job.error is None


@pytest.mark.parametrize(
    ("status", "expected_status", "expected_code"),
    [
        (JobStatus.CREATED, JobStatus.CREATED, None),
        (JobStatus.RUNNING, JobStatus.FAILED, "WORKER_INTERRUPTED"),
        (JobStatus.DONE, JobStatus.DONE, None),
        (JobStatus.FAILED, JobStatus.FAILED, "DOCUMENT_CORRUPTED"),
    ],
)
def test_recover_after_restart_only_touches_running(
    status, expected_status, expected_code
):
    job = job_in(status)

    job.recover_after_restart()

    assert job.status == expected_status
    assert (job.error or {}).get("code") == expected_code


def test_recover_after_restart_is_idempotent():
    job = job_in(JobStatus.RUNNING)

    job.recover_after_restart()
    history = job.history
    job.recover_after_restart()

    assert job.history == history


@pytest.mark.parametrize("options", [None, {}, {"a": 1}])
def test_options_are_copied_on_creation(options):
    snapshot = {} if options is None else dict(options)
    job = make_job(options=None if options is None else dict(options))
    source = {} if options is None else dict(options)
    job2 = make_job(options=source)
    source["extra"] = 2

    assert job.options == snapshot
    assert job2.options == snapshot


@pytest.mark.parametrize("mutated", ["result", "error"])
def test_stored_values_are_isolated_from_outside_changes(mutated):
    payload = {"items": [1]}
    job = job_in(JobStatus.RUNNING)
    if mutated == "result":
        job.complete(payload)
    else:
        job.fail(payload)

    payload["items"].append(2)
    getattr(job, mutated)["items"].append(3)

    assert getattr(job, mutated) == {"items": [1]}


# ---- Job.restore -----------------------------------------------------------

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def restore(status, result=None, error=None, history=None):
    return Job.restore(
        id="id-1",
        operation="extract_text",
        document_ref="documents/a",
        filename="a.txt",
        media_type="text/plain",
        options=None,
        status=status,
        result=result,
        error=error,
        created_at=NOW,
        updated_at=NOW,
        history=history,
    )


@pytest.mark.parametrize(
    ("status", "result", "error"),
    [
        (JobStatus.CREATED, None, None),
        (JobStatus.RUNNING, None, None),
        (JobStatus.DONE, RESULT, None),
        (JobStatus.FAILED, None, ERROR),
        ("done", RESULT, None),  # plain string from the database
    ],
)
def test_restore_valid_combinations(status, result, error):
    job = restore(status, result, error)

    assert job.status == JobStatus(status)
    assert job.id == "id-1"
    assert job.history == (JobStatus(status),)


@pytest.mark.parametrize(
    ("status", "result", "error"),
    [
        (JobStatus.CREATED, RESULT, None),
        (JobStatus.RUNNING, RESULT, None),
        (JobStatus.FAILED, RESULT, ERROR),
        (JobStatus.DONE, None, None),
        (JobStatus.DONE, RESULT, ERROR),
        (JobStatus.CREATED, None, ERROR),
        (JobStatus.RUNNING, None, ERROR),
        (JobStatus.FAILED, None, None),
    ],
)
def test_restore_rejects_inconsistent_state(status, result, error):
    with pytest.raises(ValueError):
        restore(status, result, error)


@pytest.mark.parametrize("status", ["", "DONE", "finished", None])
def test_restore_rejects_unknown_status(status):
    with pytest.raises(ValueError):
        restore(status)


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        (None, (JobStatus.RUNNING,)),
        ((), (JobStatus.RUNNING,)),
        (
            (JobStatus.CREATED, JobStatus.RUNNING),
            (JobStatus.CREATED, JobStatus.RUNNING),
        ),
    ],
)
def test_restore_history(history, expected):
    assert restore(JobStatus.RUNNING, history=history).history == expected


# ---- ToolRegistry ----------------------------------------------------------


class NamedTool:
    def __init__(self, name):
        self.name = name


@pytest.mark.parametrize("name", [None, ""])
def test_registry_rejects_tools_without_a_name(name):
    with pytest.raises(ValueError):
        ToolRegistry().register(NamedTool(name))


def test_registry_rejects_object_without_name_attribute():
    with pytest.raises(ValueError):
        ToolRegistry().register(object())


@pytest.mark.parametrize("operation", ["", "EXTRACT_TEXT", " extract_text", "x"])
def test_registry_lookup_is_exact(operation):
    registry = ToolRegistry()
    registry.register(NamedTool("extract_text"))

    with pytest.raises(UnknownOperationError) as exc_info:
        registry.get(operation)

    assert exc_info.value.operation == operation


@pytest.mark.parametrize(
    "names",
    [[], ["b"], ["b", "a", "c"], ["text_statistics", "extract_text"]],
)
def test_registry_operations_are_sorted(names):
    registry = ToolRegistry()
    for name in names:
        registry.register(NamedTool(name))

    assert registry.operations() == tuple(sorted(names))


def test_registry_duplicate_keeps_first_tool():
    registry = ToolRegistry()
    first = NamedTool("op")
    registry.register(first)

    with pytest.raises(DuplicateToolError) as exc_info:
        registry.register(NamedTool("op"))

    assert exc_info.value.name == "op"
    assert registry.get("op") is first


# ---- Dispatcher ------------------------------------------------------------


class StubTool:
    def __init__(self, outcome):
        self.name = "op"
        self.outcome = outcome
        self.calls = 0

    def execute(self, tool_input):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def dispatch_with(outcome, on_started=None):
    tool = StubTool(outcome)
    registry = ToolRegistry()
    registry.register(tool)
    job = make_job(operation="op")
    result = Dispatcher(registry).dispatch(job, on_started=on_started)
    return job, result, tool


@pytest.mark.parametrize(
    ("outcome", "status", "code"),
    [
        (ToolResult.success({"k": 1}), JobStatus.DONE, None),
        (
            ToolResult.failure("TEXT_NOT_FOUND", "no text"),
            JobStatus.FAILED,
            "TEXT_NOT_FOUND",
        ),
        (RuntimeError("boom"), JobStatus.FAILED, "INTERNAL_ERROR"),
        (ValueError("bad"), JobStatus.FAILED, "INTERNAL_ERROR"),
        (KeyError("k"), JobStatus.FAILED, "INTERNAL_ERROR"),
        (OSError("disk"), JobStatus.FAILED, "INTERNAL_ERROR"),
    ],
)
def test_dispatch_outcomes(outcome, status, code):
    job, result, tool = dispatch_with(outcome)

    assert job.status == status
    assert tool.calls == 1
    assert result.ok is (status == JobStatus.DONE)
    if code is None:
        assert job.result == {"k": 1}
    else:
        assert job.history == (
            JobStatus.CREATED, JobStatus.RUNNING, JobStatus.FAILED,
        )


def test_dispatch_internal_error_mentions_exception_text():
    job, result, _ = dispatch_with(RuntimeError("boom"))

    assert "boom" in job.error["message"]
    assert result.error == job.error


@pytest.mark.parametrize(
    "status", [JobStatus.RUNNING, JobStatus.DONE, JobStatus.FAILED]
)
def test_dispatch_rejects_job_that_is_not_new(status):
    tool = StubTool(ToolResult.success({"k": 1}))
    registry = ToolRegistry()
    registry.register(tool)
    job = job_in(status)
    job.operation = "op"

    with pytest.raises(InvalidJobTransitionError):
        Dispatcher(registry).dispatch(job)

    assert tool.calls == 0
    assert job.status == status


@pytest.mark.parametrize("operation", ["", "nope", "OP"])
def test_dispatch_unknown_operation_does_not_start_job(operation):
    registry = ToolRegistry()
    registry.register(StubTool(ToolResult.success({"k": 1})))
    job = make_job(operation=operation)

    with pytest.raises(UnknownOperationError):
        Dispatcher(registry).dispatch(job)

    assert job.status == JobStatus.CREATED
    assert job.history == (JobStatus.CREATED,)


@pytest.mark.parametrize(
    "options", [{}, {"a": 1}, {"a": {"b": [1, 2]}}]
)
def test_dispatch_passes_job_data_to_tool(options):
    received = []

    class Spy:
        name = "op"

        def execute(self, tool_input):
            received.append(tool_input)
            return ToolResult.success({"k": 1})

    registry = ToolRegistry()
    registry.register(Spy())
    job = make_job(operation="op", options=options)

    Dispatcher(registry).dispatch(job)

    (tool_input,) = received
    assert tool_input == ToolInput(
        job_id=job.id,
        document_ref="documents/a",
        filename="a.txt",
        media_type="text/plain",
        options=options,
    )


# ---- Tool contract ---------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "issues"),
    [
        ({}, []),
        ({"a": 1}, ["Unknown option: a"]),
        ({"b": 1, "a": 2}, ["Unknown option: a", "Unknown option: b"]),
        (None, ["Options must be an object."]),
        ([], ["Options must be an object."]),
        ("x", ["Options must be an object."]),
        (0, ["Options must be an object."]),
        ([("a", 1)], ["Options must be an object."]),
    ],
)
def test_validate_options(options, issues):
    details = validate_options(options)

    assert [d.issue for d in details] == issues
    assert all(d.field == "options" for d in details)


@pytest.mark.parametrize(
    ("ok", "data", "error"),
    [
        (True, None, None),
        (True, {"a": 1}, ToolError("X", "m")),
        (False, None, None),
        (False, {"a": 1}, ToolError("X", "m")),
        (False, {"a": 1}, None),
    ],
)
def test_tool_result_invariants(ok, data, error):
    with pytest.raises(ValueError):
        ToolResult(ok=ok, data=data, error=error)


@pytest.mark.parametrize(
    "details",
    [
        [],
        (),
        [ErrorDetail("f", "i")],
        (ErrorDetail("f", "i"), ErrorDetail("g", "j")),
    ],
)
def test_tool_error_serialization(details):
    error = ToolError("CODE", "msg", details)

    assert isinstance(error.details, tuple)
    assert error.to_dict() == {
        "code": "CODE",
        "message": "msg",
        "details": [{"field": d.field, "issue": d.issue} for d in details],
    }


# ---- Text counting rules ---------------------------------------------------


def tool_input(ref, media_type="text/plain"):
    return ToolInput("j", ref, "f", media_type, {})


def run_tool(tool_class, tmp_path, data):
    (tmp_path / "doc").write_bytes(data)
    return tool_class(LocalDocumentReader(tmp_path)).execute(tool_input("doc"))


@pytest.mark.parametrize(
    ("text", "words", "chars"),
    [
        ("a", 1, 1),
        ("a b", 2, 3),
        ("  a   b  ", 2, 9),
        ("a\tb\nc", 3, 5),
        ("a\r\nb", 2, 4),
        ("a b", 2, 3),  # non-breaking space separates words
        ("слово другое", 2, 12),
        ("😀", 1, 1),  # one code point, not UTF-8 bytes
        ("é", 1, 2),  # combining accent counts as a code point
        ("one-two", 1, 7),
        ("x" * 10_000, 1, 10_000),
    ],
)
def test_statistics_counting_rules(tmp_path, text, words, chars):
    result = run_tool(TextStatisticsTool, tmp_path, text.encode("utf-8"))

    assert result.ok
    assert result.data == {
        "word_count": words,
        "character_count": chars,
        "page_count": None,
    }


@pytest.mark.parametrize(
    "data", [b"", b" ", b"\n\n", b"\t \r\n", " ".encode(), b"\xef\xbb\xbf"]
)
@pytest.mark.parametrize("tool_class", [ExtractTextTool, TextStatisticsTool])
def test_blank_text_is_text_not_found(tmp_path, tool_class, data):
    result = run_tool(tool_class, tmp_path, data)

    assert not result.ok
    assert result.error.code == "TEXT_NOT_FOUND"


@pytest.mark.parametrize(
    "data", [b"\xff\xfe", b"\x80", b"\xc3\x28", "текст".encode("cp1251")]
)
@pytest.mark.parametrize("tool_class", [ExtractTextTool, TextStatisticsTool])
def test_non_utf8_text_is_unsupported_format(tmp_path, tool_class, data):
    result = run_tool(tool_class, tmp_path, data)

    assert not result.ok
    assert result.error.code == "UNSUPPORTED_FORMAT"


@pytest.mark.parametrize("media_type", ["", "text/html", "image/png", "TEXT/PLAIN", "application/pdf; x"])
@pytest.mark.parametrize("tool_class", [ExtractTextTool, TextStatisticsTool])
def test_media_type_must_match_exactly(tmp_path, tool_class, media_type):
    (tmp_path / "doc").write_bytes(b"hello")

    result = tool_class(LocalDocumentReader(tmp_path)).execute(
        tool_input("doc", media_type)
    )

    assert not result.ok
    assert result.error.code == "UNSUPPORTED_FORMAT"
    assert result.error.details[0].field == "media_type"


# ---- DocumentReader --------------------------------------------------------


def make_pdf(pages):
    document = pymupdf.open()
    for text in pages:
        page = document.new_page()
        if text:
            page.insert_text((72, 72), text)
    data = document.tobytes()
    document.close()
    return data


@pytest.mark.parametrize("pages", [["one"], ["one", "two"], ["a", "", "c"], [""] * 4])
def test_pdf_page_count(tmp_path, pages):
    (tmp_path / "doc").write_bytes(make_pdf(pages))

    result = LocalDocumentReader(tmp_path).read("doc")

    assert result.format == "pdf"
    assert result.page_count == len(pages)


@pytest.mark.parametrize(
    ("prefix_size", "expected_format"),
    [(0, "pdf"), (10, "pdf"), (1000, "pdf"), (1100, "txt")],
)
def test_pdf_signature_is_searched_in_first_kilobyte(
    tmp_path, prefix_size, expected_format
):
    data = b"\n" * prefix_size + make_pdf(["hello"])
    (tmp_path / "doc").write_bytes(data)

    try:
        result = LocalDocumentReader(tmp_path).read("doc")
        assert result.format == expected_format
    except DocumentReadError as exc:  # signature beyond the window: not a text
        assert expected_format == "txt"
        assert exc.code == "UNSUPPORTED_FORMAT"


@pytest.mark.parametrize(
    "ref",
    ["../outside", "a/../../outside", "/etc/passwd", "sub/../../x", "..", ""],
)
def test_references_outside_storage_are_rejected(tmp_path, ref):
    root = tmp_path / "root"
    root.mkdir()

    with pytest.raises(DocumentReadError) as exc_info:
        LocalDocumentReader(root).read(ref)

    assert exc_info.value.code == "DOCUMENT_READ_FAILED"


def test_pdf_without_pages_is_corrupted(tmp_path, monkeypatch):
    class NoPages:
        needs_pass = False
        page_count = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(pymupdf, "open", lambda **kwargs: NoPages())
    (tmp_path / "doc").write_bytes(b"%PDF-1.4")

    with pytest.raises(DocumentReadError) as exc_info:
        LocalDocumentReader(tmp_path).read("doc")

    assert exc_info.value.code == "DOCUMENT_CORRUPTED"


# ---- Cases found by the AI gap analysis (docs/ai-test-gap-analysis.md) -----


def test_gap_non_string_option_keys_are_reported(tmp_path):
    details = validate_options({1: "x", "a": "y"})

    assert [d.issue for d in details] == ["Unknown option: 1", "Unknown option: a"]


def test_gap_symlink_leading_outside_storage_is_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "secret").write_text("secret")
    try:
        (root / "link").symlink_to(tmp_path / "secret")
    except OSError:
        pytest.skip("создание симлинков недоступно на этой машине")

    with pytest.raises(DocumentReadError) as exc_info:
        LocalDocumentReader(root).read("link")

    assert exc_info.value.code == "DOCUMENT_READ_FAILED"


def test_gap_nul_byte_in_txt_is_ordinary_text(tmp_path):
    (tmp_path / "doc").write_bytes(b"a\x00b c")

    result = LocalDocumentReader(tmp_path).read("doc")

    assert (result.format, result.text) == ("txt", "a\x00b c")


def test_gap_concurrent_complete_and_fail_exactly_one_wins():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    for _ in range(20):
        job = job_in(JobStatus.RUNNING)
        barrier = Barrier(2)

        def attempt(action):
            barrier.wait()
            try:
                action()
                return True
            except InvalidJobTransitionError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(
                pool.map(
                    attempt,
                    [lambda: job.complete(RESULT), lambda: job.fail(ERROR)],
                )
            )

        assert sorted(outcomes) == [False, True]
        assert len(job.history) == 3
        assert (job.result is None) != (job.error is None)


@pytest.mark.xfail(
    strict=True,
    reason="Known defect: Dispatcher leaves the Job in 'running' when a Tool "
    "returns a malformed result (see docs/ai-test-gap-analysis.md, G-01)",
)
@pytest.mark.parametrize(
    "malformed",
    [
        None,
        SimpleNamespace(ok=True, data=None, error=None),
        SimpleNamespace(ok=False, data=None, error=None),
    ],
    ids=["none", "ok-without-data", "failed-without-error"],
)
def test_gap_malformed_tool_result_must_not_leave_job_running(malformed):
    registry = ToolRegistry()
    registry.register(StubTool(malformed))
    job = make_job(operation="op")

    try:
        Dispatcher(registry).dispatch(job)
    except Exception:
        pass

    assert job.status == JobStatus.FAILED
