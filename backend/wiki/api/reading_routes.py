"""已发布知识、证据、资料和缺口的同源只读接口。"""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from ..application.issue_reader import RunIssues
from ..application.knowledge_graph import KnowledgeGraph
from ..application.reader import Evidence, Gap, Language, MaterialText, Page, PageLink, ReadingService
from ..domain.materials import BuildError
from .material_routes import _error_response


class _ReadingRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route(request)
            except BuildError as error:
                return _error_response(error)
            except RequestValidationError as error:
                fields = tuple(dict.fromkeys(str(item["loc"][-1]) for item in error.errors()))
                return _error_response(BuildError(422, "INVALID_INPUT", "读取参数无效。", fields))

        return handle


def reading_router(getter: Callable[[], ReadingService]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/runs", route_class=_ReadingRoute)

    @router.get("/{run_id}/pages", response_model=None)
    def pages(run_id: str, q: Annotated[str | None, Query(min_length=1)] = None) -> list[PageLink]:
        return getter().pages(run_id, q)

    @router.get("/{run_id}/pages/{page_id}", response_model=None)
    def page(run_id: str, page_id: str) -> Page:
        return getter().page(run_id, page_id)

    @router.get("/{run_id}/graph", response_model=None)
    def graph(run_id: str) -> KnowledgeGraph:
        return getter().graph(run_id)

    @router.get("/{run_id}/citations/{cid}", response_model=None)
    def citation(run_id: str, cid: str) -> Evidence:
        return getter().citation(run_id, cid)

    @router.get("/{run_id}/documents/{doc_id}", response_model=None)
    def document(run_id: str, doc_id: str, lang: Language = "zh") -> MaterialText:
        return getter().document(run_id, doc_id, lang)

    @router.get("/{run_id}/gaps", response_model=None)
    def gaps(run_id: str) -> list[Gap]:
        return getter().gaps(run_id)

    @router.get("/{run_id}/issues", response_model=None)
    def issues(run_id: str) -> RunIssues:
        return getter().issues(run_id)

    return router
