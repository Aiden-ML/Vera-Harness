"""Keep catalog reads bounded by metadata and preserve live catalog behavior."""

import tracemalloc

from vera.desktop.service import DesktopService
from vera.desktop.store import DesktopStore


def test_catalog_does_not_materialize_large_conversation_history(tmp_path):
    """Listing one chat must not allocate its multi-megabyte transcript in Python."""
    service = DesktopService(tmp_path / "state")
    try:
        value = service.store.create_session({"cwd": str(tmp_path)})
        value["meta"].update(name="含图片的长对话", custom={"labels": ["保留", "metadata"]})
        value["messages"] = [{"kind": "user", "text": "history " * 500_000}]
        value["runtimeMessages"] = value["messages"]
        service.store.save("session", value["meta"]["sessionId"], value)

        tracemalloc.start()
        try:
            catalog = service.metas()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert catalog == [value["meta"]]
        assert peak < 1_000_000
        catalog[0]["custom"]["labels"].append("detached")
        assert service.metas() == [value["meta"]]
    finally:
        service.close()


def test_catalog_preserves_filtering_pagination_and_external_changes(tmp_path):
    """Projected reads must stay authoritative without a second metadata cache."""
    service = DesktopService(tmp_path / "state")
    project = tmp_path / "project"
    other = tmp_path / "other"
    project.mkdir()
    other.mkdir()
    try:
        assert service.metas() == []
        values = []
        for index, (workspace, name) in enumerate(((project, "Beta"), (project, "Alpha"), (other, "中文"))):
            value = service.store.create_session({"cwd": str(workspace)})
            value["meta"].update(name=name, createdAt=index + 1, modifiedAt=index + 10)
            service.save_session(value)
            values.append(value)
        service.store.save("delegated-session", "child", {"meta": {"sessionId": "child"}})
        first, second, third = [value["meta"] for value in values]
        query = {"cwd": str(project.resolve()), "sort": "name", "limit": 1}
        page = service.invoke("querySessionCatalog", {"query": query})
        assert page["sessions"] == [second] and page["total"] == 2 and page["nextCursor"] == "1"
        assert service.invoke("querySessionCatalog", {"query": query | {"cursor": "1"}})["sessions"] == [first]
        assert service.invoke("querySessionCatalog", {"query": {"search": "ALPHA"}})["sessions"] == [second]
        assert service.invoke("listSessions", {"cwd": str(other.resolve())}) == [third]

        external = DesktopStore(service.store.directory)
        updated = external.get("session", second["sessionId"])
        updated["meta"].update(name="Renamed", archivedAt=20, modifiedAt=30, archiveRevision=1)
        external.save("session", second["sessionId"], updated)
        assert service.invoke("querySessionCatalog", {"query": {"archived": True}})["sessions"] == [updated["meta"]]
        assert service.invoke("querySessionCatalog", {"query": query})["sessions"] == [first]
        references = [{"sessionFile": second["sessionFile"]}]
        verified = service.invoke("verifySessionCatalog", {"references": references})
        assert verified[0]["status"] == "archived" and verified[0]["meta"] == updated["meta"]
        projects = service.invoke("querySessionProjects")["projects"]
        project_row = next(row for row in projects if row["cwd"] == str(project.resolve()))
        assert project_row == {"cwd": str(project.resolve()), "sessionCount": 2, "archivedCount": 1, "lastActive": 30}

        external.delete("session", second["sessionId"])
        assert service.invoke("verifySessionCatalog", {"references": references})[0]["status"] == "missing"
        assert {meta["sessionId"] for meta in service.metas()} == {first["sessionId"], third["sessionId"]}
    finally:
        service.close()
