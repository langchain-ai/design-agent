"""Delivery: the local upload tool and the exactly-once ledger."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse, FileUploadResponse
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage

from design_agent.tools.delivery import (
    UPLOADED,
    DeliveredFile,
    DeliveryLedgerMiddleware,
    LocalOutputAdapter,
    build_upload_tool,
    ledger_path,
    thread_folder,
)


class FakeBackend:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return [
            FileDownloadResponse(
                path=p,
                content=self.files.get(p),
                error=None if p in self.files else "file_not_found",
            )
            for p in paths
        ]

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        self.files.update(files)
        return [FileUploadResponse(path=p) for p, _ in files]

    def execute(self, command: str, timeout: int | None = None) -> ExecuteResponse:
        lines = []
        for path, content in self.files.items():
            if path in command:
                lines.append(f"{hashlib.sha256(content).hexdigest()}  {path}")
        return ExecuteResponse(output="\n".join(lines), exit_code=0)


class Runtime:
    config: dict[str, Any] = {"configurable": {"thread_id": "t-1"}}


def test_ledger_path_groups_by_project() -> None:
    assert (
        ledger_path("/workspace/projects/card/renders/a.png")
        == "/workspace/projects/card/DELIVERY.json"
    )
    assert ledger_path("/workspace/attachments/a.png") == "/workspace/projects/DELIVERY.json"


def test_upload_tool_copies_files_and_refuses_paths_outside_workspace(tmp_path: Path) -> None:
    backend = FakeBackend({"/workspace/projects/card/a.png": b"png-bytes"})
    tool = build_upload_tool(
        adapter=LocalOutputAdapter(tmp_path),
        backend_for=lambda _rt: backend,  # type: ignore[arg-type,return-value]
        thread_id_for=lambda _rt: "t-1",
    )
    func = tool.func  # type: ignore[attr-defined]
    assert func(paths=["/workspace/projects/card/a.png"], runtime=Runtime()) == UPLOADED
    assert (tmp_path / "t-1/a.png").read_bytes() == b"png-bytes"
    assert "under /workspace" in func(paths=["/etc/passwd"], runtime=Runtime())
    assert "could not be read" in func(paths=["/workspace/missing.png"], runtime=Runtime())


def _request(paths: list[str]) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={
            "name": "upload_files",
            "args": {"paths": paths},
            "id": "call-1",
            "type": "tool_call",
        },
        tool=None,
        state={"messages": []},
        runtime=Runtime(),  # type: ignore[arg-type]
    )


def test_ledger_sends_once_and_records_only_confirmed_uploads() -> None:
    backend = FakeBackend(
        {"/workspace/projects/card/a.png": b"A", "/workspace/projects/card/b.png": b"B"}
    )
    ledger = DeliveryLedgerMiddleware(
        lambda _rt: backend, thread_id_for=lambda _rt: "t-1", clock=lambda: 1.0
    )  # type: ignore[arg-type,return-value]
    sent: list[list[str]] = []

    def handler(request: ToolCallRequest) -> ToolMessage:
        sent.append(request.tool_call["args"]["paths"])
        return ToolMessage(content=UPLOADED, tool_call_id="call-1")

    ledger.wrap_tool_call(_request(["/workspace/projects/card/a.png"]), handler)
    again = ledger.wrap_tool_call(_request(["/workspace/projects/card/a.png"]), handler)
    assert "Already delivered" in str(again.content)  # type: ignore[union-attr]
    ledger.wrap_tool_call(
        _request(["/workspace/projects/card/a.png", "/workspace/projects/card/b.png"]), handler
    )
    assert sent == [["/workspace/projects/card/a.png"], ["/workspace/projects/card/b.png"]]
    record = json.loads(backend.files["/workspace/projects/card/DELIVERY.json"])
    assert [d["path"] for d in record["deliveries"]] == [
        "/workspace/projects/card/a.png",
        "/workspace/projects/card/b.png",
    ]


def test_ledger_records_nothing_when_the_upload_failed() -> None:
    backend = FakeBackend({"/workspace/projects/card/a.png": b"A"})
    ledger = DeliveryLedgerMiddleware(lambda _rt: backend, thread_id_for=lambda _rt: "t-1")  # type: ignore[arg-type,return-value]
    ledger.wrap_tool_call(
        _request(["/workspace/projects/card/a.png"]),
        lambda _r: ToolMessage(content="File upload failed.", tool_call_id="call-1"),
    )
    assert "/workspace/projects/card/DELIVERY.json" not in backend.files


def test_a_changed_file_with_the_same_path_is_sent_again() -> None:
    backend = FakeBackend({"/workspace/projects/card/a.png": b"A"})
    ledger = DeliveryLedgerMiddleware(lambda _rt: backend, thread_id_for=lambda _rt: "t-1")  # type: ignore[arg-type,return-value]
    sent: list[list[str]] = []

    def handler(request: ToolCallRequest) -> ToolMessage:
        sent.append(request.tool_call["args"]["paths"])
        return ToolMessage(content=UPLOADED, tool_call_id="call-1")

    ledger.wrap_tool_call(_request(["/workspace/projects/card/a.png"]), handler)
    backend.files["/workspace/projects/card/a.png"] = b"A2"
    ledger.wrap_tool_call(_request(["/workspace/projects/card/a.png"]), handler)
    assert len(sent) == 2


def test_thread_folder_keeps_clean_ids_and_avoids_collisions(tmp_path: Path) -> None:
    assert thread_folder(tmp_path, "t-1") == tmp_path / "t-1"
    slack_id = "slack-T0TEST-C0TEST-1712345678.000100"
    assert thread_folder(tmp_path, slack_id) == tmp_path / slack_id

    colon = thread_folder(tmp_path, "team:launch")
    hyphen = thread_folder(tmp_path, "team-launch")
    assert colon != hyphen
    assert colon.parent == tmp_path

    long_a = "a" * 80 + "-1"
    long_b = "a" * 80 + "-2"
    folder_a = thread_folder(tmp_path, long_a)
    folder_b = thread_folder(tmp_path, long_b)
    assert folder_a != folder_b
    assert folder_a.parent == tmp_path and folder_b.parent == tmp_path
    assert len(folder_a.name) <= 80 and len(folder_b.name) <= 80

    for special in ("", ".", "..", "../escape", "trailing."):
        resolved = thread_folder(tmp_path, special).resolve()
        assert resolved.parent == tmp_path.resolve()


def test_local_output_adapter_preserves_distinct_files_with_same_name(tmp_path: Path) -> None:
    adapter = LocalOutputAdapter(tmp_path)
    adapter.deliver("t-1", [DeliveredFile("card.png", b"v1")])
    adapter.deliver("t-1", [DeliveredFile("card.png", b"v1")])
    adapter.deliver("t-1", [DeliveredFile("card.png", b"v2")])
    adapter.deliver("t-1", [DeliveredFile("card.png", b"v2")])
    adapter.deliver("t-1", [DeliveredFile("card.png", b"v3")])

    folder = adapter.folder("t-1")
    assert sorted(p.name for p in folder.iterdir()) == ["card-2.png", "card-3.png", "card.png"]
    assert (folder / "card.png").read_bytes() == b"v1"
    assert (folder / "card-2.png").read_bytes() == b"v2"
    assert (folder / "card-3.png").read_bytes() == b"v3"


def test_ledger_passes_through_empty_paths_and_deduplicates_hash_lookup() -> None:
    downloads: list[list[str]] = []

    class TrackingBackend(FakeBackend):
        def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
            downloads.append(list(paths))
            return super().download_files(paths)

    backend = TrackingBackend({"/workspace/projects/card/a.png": b"A"})
    ledger = DeliveryLedgerMiddleware(lambda _rt: backend, thread_id_for=lambda _rt: "t-1")  # type: ignore[arg-type,return-value]
    passed: list[list[str]] = []

    def handler(request: ToolCallRequest) -> ToolMessage:
        passed.append(list(request.tool_call["args"]["paths"]))
        return ToolMessage(content="validation error", tool_call_id="call-1")

    empty_reply = ledger.wrap_tool_call(_request([]), handler)
    assert passed == [[]]
    assert isinstance(empty_reply, ToolMessage) and empty_reply.content == "validation error"

    ledger.wrap_tool_call(
        _request(["/workspace/projects/card/a.png", "/workspace/projects/card/a.png"]),
        lambda _r: ToolMessage(content="duplicate path", tool_call_id="call-1"),
    )
    assert downloads == [["/workspace/projects/card/DELIVERY.json"]], (
        "duplicate paths still use sha256sum instead of downloading the file"
    )
