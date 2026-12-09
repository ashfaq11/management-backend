"""system routes."""



from fastapi import APIRouter


def build(ctx) -> APIRouter:
    router = APIRouter()
    db = ctx.db

    @router.get("/api/health")
    def health():
        db.one("SELECT 1")  # fails (500) if the database is unreachable, so the load balancer sees it
        return {"ok": True}

    return router
