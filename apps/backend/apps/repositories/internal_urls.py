"""
NEX Repositories — Internal URL Routing (Machine-to-Machine).

Mounts authenticated endpoints for Agent Runtime to synchronize index batches.
Namespaced under api_v1:internal_repositories.
Protected by HasInternalServiceKey permission.
"""

from django.urls import path

from apps.repositories.views import (
    InternalRepositoryIndexBatchView,
    InternalRepositoryIntelligenceView,
    InternalRepositorySearchView,
)

app_name = "internal_repositories"

urlpatterns = [
    path("<uuid:id>/index-batch/", InternalRepositoryIndexBatchView.as_view(), name="repository-index-batch"),
    path("<uuid:id>/intelligence/", InternalRepositoryIntelligenceView.as_view(), name="repository-intelligence"),
    path("<uuid:id>/search/", InternalRepositorySearchView.as_view(), name="repository-search"),
]
