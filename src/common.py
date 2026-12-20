"""Compatibility imports for older Tellio scripts."""
from tellio.core.arguments import chapter_parser
from tellio.core.config import CONFIG, ROOT, load_config
from tellio.adapters.storage import chapter_dir, film_dir, load_json, parse_chapters, save_json, set_status, story_dir
from tellio.text import SCENE_MARK
