"""Provider registry: maps a session's git remote to a project and its issue tracker."""
from __future__ import annotations

from ..config import Settings
from .base import Issue, Project, Provider, ProviderError, PullSignals, PullsUnreadable, TicketInfo, TokenAccess, Unknown
from .github import GitHub

__all__ = ["Issue", "Project", "Provider", "ProviderError", "PullSignals",
           "PullsUnreadable", "Registry", "TicketInfo", "TokenAccess",
           "default_registry"]


class Registry:
    def __init__(self, providers: list[Provider]):
        self.providers = providers
        self.unknown = Unknown()
        self._by_name = {p.name: p for p in providers}

    def resolve(self, remote: str | None, cwd: str | None, owner: str | None = None) -> Project:
        """The project of a session; `owner` scopes sessions without a remote to their machine."""
        if remote:
            for provider in self.providers:
                project = provider.parse_remote(remote)
                if project:
                    return project
        return self.unknown.project(remote, cwd, owner)

    def get(self, name: str) -> Provider:
        return self._by_name.get(name, self.unknown)


def default_registry(settings: Settings) -> Registry:
    return Registry([GitHub(settings.github_token, settings.github_api_url)])
