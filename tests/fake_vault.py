"""An injected store, never selectable through application configuration."""

from unittest.mock import patch

from codex_pair import vault


class MemoryVault:
    def __init__(self):
        self.items = {}

    def get_password(self, service, user):
        return self.items.get((service, user))

    def set_password(self, service, user, value):
        self.items[service, user] = value

    def delete_password(self, service, user):
        del self.items[service, user]


def use_test_vault(test):
    store = MemoryVault()
    test.enterContext(patch.object(vault, "backend", return_value=store))
    return store
