"""Optional runtime fields shared by the CLI registrations."""
from dataclasses import fields

import src.extension_api as extension_api


def supported_fields(contract: type, **options):
    names = {field.name for field in fields(contract)}
    return {name: value for name, value in options.items() if name in names}


def tool_images() -> frozenset[str]:
    # 等同于新版 Core 的 TOOLS_IMAGES。旧版 Core 没有这项能力，声明了只会在每次加载时告警。
    return extension_api.SESSION_RUNTIME_CAPABILITIES & {"tools.images"}
