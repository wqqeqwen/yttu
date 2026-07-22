"""
Claude Code 无头模式调用封装（走订阅额度）
用法：在 strategy_engine.py 中替换原来的 OpenRouter/DeepSeek HTTP 调用。

前提：
  1. VPS 已安装 Claude Code 并用订阅账号登录过（claude login）
  2. 环境变量中【不能】有 ANTHROPIC_API_KEY，否则会按 API 计费
  3. CLI 版本不同参数可能有差异，先跑 `claude --help` 核对
"""
import json
import subprocess
from utils.logger import get_logger

logger = get_logger("btc_trader.claude_code")


class ClaudeCodeClient:
    def __init__(self, model: str = "sonnet", timeout: int = 300):
        self.model = model          # "sonnet" / "haiku" / "opus"，省额度建议 haiku
        self.timeout = timeout

    def call(self, system_prompt: str, user_message: str) -> str | None:
        """
        调用 claude -p，返回模型输出文本；失败返回 None（由上层降级处理）。
        """
        # 在消息里明确禁止使用工具，保证它只做纯推理输出决策 JSON
        guard = (
            "\n\n【重要】不要读取文件、不要执行命令、不要使用任何工具。"
            "直接基于上面提供的数据完成分析，只输出要求格式的决策 JSON。"
        )
        cmd = [
            "claude", "-p",
            "--model", self.model,
            "--output-format", "json",
            "--append-system-prompt", system_prompt,
            "--max-turns", "1",
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=user_message + guard,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            if proc.returncode != 0:
                logger.error(f"claude -p 退出码 {proc.returncode}: {proc.stderr[:500]}")
                return None
            data = json.loads(proc.stdout)
            # --output-format json 的最终回答在 result 字段
            result = data.get("result")
            if not result:
                logger.error(f"claude -p 返回中没有 result 字段: {proc.stdout[:500]}")
                return None
            # 额度耗尽等错误有时也以正常 JSON 返回，做个粗筛
            if data.get("is_error"):
                logger.error(f"claude -p 返回错误: {result[:500]}")
                return None
            return result
        except subprocess.TimeoutExpired:
            logger.error(f"claude -p 超时（>{self.timeout}s）")
            return None
        except (json.JSONDecodeError, OSError) as e:
            logger.error(f"claude -p 调用失败: {e}")
            return None


class LLMWithFallback:
    """
    首选 Claude Code（订阅额度），失败自动降级到原有的 HTTP 后端（DeepSeek 等）。
    命中限额、断网、CLI 异常时，交易系统不会失明。
    """
    def __init__(self, claude_client: ClaudeCodeClient, http_fallback_fn=None):
        self.claude = claude_client
        self.http_fallback = http_fallback_fn  # 传入原有的 HTTP 调用函数，可为 None

    def call(self, system_prompt: str, user_message: str) -> str | None:
        result = self.claude.call(system_prompt, user_message)
        if result is not None:
            return result

        logger.warning("Claude Code 调用失败，尝试降级到备用 API")
        if self.http_fallback is not None:
            try:
                return self.http_fallback(system_prompt, user_message)
            except Exception as e:
                logger.error(f"备用 API 也失败: {e}")

        # 两条路都断：返回 None，上层应视为"本轮观望/仅保守管理"
        logger.critical("所有 LLM 通道均不可用，本轮应跳过开仓类决策")
        return None
