"""NEX MCP Tool System Application Configuration."""

from django.apps import AppConfig


class McpConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.mcp"
    verbose_name = "NEX MCP Tool System"
