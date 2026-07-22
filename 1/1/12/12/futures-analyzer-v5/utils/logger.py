import os, logging
def setup_logger(level="INFO", log_file="logs/analyzer.log"):
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(log_file, encoding="utf-8")])
def get_logger(name):
    return logging.getLogger(name)
