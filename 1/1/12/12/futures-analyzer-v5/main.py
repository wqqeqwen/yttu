"""
国内期货分析系统（v5）

用法:
    python main.py --trigger 1h              # 单次分析（GitHub Actions 用）
    python main.py --trigger 4h --symbol hc  # 只分析热卷
    python main.py                           # 长驻调度模式（Codespace 用）
"""
import sys, signal, argparse
from utils.config import load_config
from utils.logger import setup_logger, get_logger
from core.pipeline import AnalysisPipeline

logger = get_logger("futures.main")


def main():
    parser = argparse.ArgumentParser(description="国内期货分析系统 v5")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--trigger", choices=["4h", "1h"], help="单次运行后退出")
    parser.add_argument("--symbol", default=None, help="只分析指定品种 hc/c/l/sf")
    args = parser.parse_args()

    config = load_config(args.config)
    setup_logger(config.log_level, config.log_file)
    logger.info("=" * 50)
    logger.info("国内期货分析系统 v5 启动")
    logger.info(f"品种: {', '.join(s.name for s in config.symbols)}")
    logger.info("=" * 50)

    pipeline = AnalysisPipeline(config)

    # 单次运行模式（GitHub Actions）
    if args.trigger:
        logger.info(f"单次模式: trigger={args.trigger}")
        if not pipeline.engine.ping():
            logger.critical("LLM连接失败"); sys.exit(1)
        pipeline.run(args.trigger, args.symbol)
        logger.info("完成")
        return

    # 长驻调度模式（Codespace）
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    def handle_signal(signum, frame):
        logger.info(f"关闭: signal_{signum}"); sys.exit(0)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    pipeline.startup()

    scheduler = BlockingScheduler(timezone="Asia/Shanghai")

    # 上午盘
    scheduler.add_job(
        pipeline.run,
        CronTrigger(hour="9,10", minute="0,30"),
        args=["30m"],
        id="am1"
    )
    scheduler.add_job(
        pipeline.run,
        CronTrigger(hour="11", minute="0,30"),
        args=["30m"],
        id="am2"
    )
    # 下午盘
    scheduler.add_job(
        pipeline.run,
        CronTrigger(hour="13,14", minute="0,30"),
        args=["30m"],
        id="pm"
    )
    # 夜盘
    scheduler.add_job(
        pipeline.run,
        CronTrigger(hour="21,22", minute="0,30"),
        args=["30m"],
        id="night"
    )

    logger.info("调度任务:")
    for job in scheduler.get_jobs():
        logger.info(f"  {job.name}: {job.trigger}")
    scheduler.start()


if __name__ == "__main__":
    main()
