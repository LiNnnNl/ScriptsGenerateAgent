"""Action and expression specialist post-processing."""

from ..llm_json_client import LLMJsonClient
from .action import ActionSelectionStage
from .expression import ExpressionSelectionStage


def run_performance_pipeline(script, resource_loader, progress_callback=None, native_scenes=None):
    # Native four-file releases are already approved. Selecting resources here
    # would either invalidate their hashes or be silently lost at publication.
    if native_scenes is not None:
        return {"ok": True, "enriched_script": script, "skipped": "native_release_immutable"}
    warnings = []
    enriched = script
    try:
        client = LLMJsonClient(model_env="PERFORMANCE_MODEL")
        try:
            action_result = ActionSelectionStage(enriched, resource_loader, client, progress_callback).run()
            enriched = action_result["script"]
            warnings.extend(action_result.get("warnings", []))
        except RuntimeError:
            warnings.append({"code": "ACTION_SERVICE_UNAVAILABLE", "path": "$", "message": "动作模型暂不可用，已保留剧本的动作描述和可用动作。"})
        try:
            enriched = ExpressionSelectionStage(enriched, resource_loader, client, progress_callback).run()["script"]
        except RuntimeError:
            warnings.append({"code": "EXPRESSION_SERVICE_UNAVAILABLE", "path": "$", "message": "表情模型暂不可用，已保留剧本的表情设置。"})
        return {"ok": True, "enriched_script": enriched, "warnings": warnings}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


__all__ = ["ActionSelectionStage", "ExpressionSelectionStage", "run_performance_pipeline"]
