"""NEX Agent Runs Application Configuration."""

from django.apps import AppConfig


class AgentRunsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.agent_runs"
    verbose_name = "NEX Agent Run Management"

