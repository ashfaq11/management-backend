"""ai routes."""
import datetime as dt

from fastapi import APIRouter, Depends, HTTPException

from .. import ai as ai_service


def build(ctx) -> APIRouter:
    router = APIRouter()
    app = ctx.app
    db = ctx.db
    admin = ctx.admin
    member = ctx.member

    @router.get("/api/ai/status")
    def ai_status(u=Depends(member)):
        configured = db.one("SELECT 1 FROM spa_ai_settings WHERE spa_id=%s", (u["spa"],))
        return {"enabled": bool(configured)}

    @router.put("/api/ai/settings")
    def set_ai_settings(b: ai_service.AiKeyIn, u=Depends(admin)):
        key = (b.gemini_api_key or "").strip() or None
        if key:
            db.run(
                """INSERT INTO spa_ai_settings(spa_id,gemini_api_key,updated_by,updated_at)
                   VALUES(%s,%s,%s,now())
                   ON CONFLICT(spa_id) DO UPDATE SET gemini_api_key=EXCLUDED.gemini_api_key,
                     updated_by=EXCLUDED.updated_by,updated_at=now()""",
                (u["spa"], key, u["id"]),
            )
        else:
            db.run("DELETE FROM spa_ai_settings WHERE spa_id=%s", (u["spa"],))
        return {"enabled": key is not None}

    @router.post("/api/ai/ask")
    def ask_ai(b: ai_service.AskIn, u=Depends(member)):
        setting = db.one("SELECT gemini_api_key FROM spa_ai_settings WHERE spa_id=%s", (u["spa"],))
        if not setting:
            raise HTTPException(404, "Ask AI is not configured. An admin can add the Gemini API key in Account settings.")
        # Per-user sliding window: 20 questions in ten minutes.
        now = dt.datetime.now().timestamp()
        attempts = getattr(app.state, "ai_attempts", {})
        recent = [stamp for stamp in attempts.get(u["id"], []) if now - stamp < 600]
        if len(recent) >= 20:
            raise HTTPException(429, "Too many questions in a short time. Try again in a few minutes.")
        recent.append(now)
        attempts[u["id"]] = recent
        app.state.ai_attempts = attempts
        context = ai_service.business_context(db, u["spa"])
        answer = ai_service.answer_question(
            key=setting["gemini_api_key"], question=b.question,
            history=b.history, context=context,
        )
        return {"answer": answer}

    return router
