"""NEX Repositories — Serializers for GitHub Authorization & Installations."""

from __future__ import annotations

from typing import Any

from rest_framework import serializers

from apps.repositories.models import (
    CodeChunk,
    CodeDependency,
    CodeSymbol,
    GitHubInstallation,
    GitOperation,
    IndexedFile,
    PullRequest,
    Repository,
    RepositoryIndex,
)


class GitHubInstallationSerializer(serializers.ModelSerializer[GitHubInstallation]):
    """Serializer for public presentation of an authorized GitHub App installation."""

    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = GitHubInstallation
        fields = [
            "id",
            "installation_id",
            "account_login",
            "account_type",
            "account_avatar_url",
            "target_type",
            "permissions",
            "status",
            "is_active",
            "installed_at",
            "last_synced_at",
        ]
        read_only_fields = fields


class GitHubInstallInitResponseSerializer(serializers.Serializer):
    """Response payload for GitHub installation initiation."""

    install_url = serializers.URLField(help_text="Redirect URL to official GitHub App installation.")
    state = serializers.CharField(help_text="Cryptographic state token for CSRF & binding protection.")


class GitHubStatusResponseSerializer(serializers.Serializer):
    """System and user-level GitHub integration status."""

    configured = serializers.BooleanField(help_text="Whether backend GitHub App credentials are set.")
    app_slug = serializers.CharField(help_text="Configured GitHub App slug identifier.")
    connected = serializers.BooleanField(help_text="Whether user has at least one active installation.")
    installations_count = serializers.IntegerField(help_text="Number of active installations.")
    installations = GitHubInstallationSerializer(many=True, help_text="Active user installations.")


class RepositorySerializer(serializers.ModelSerializer[Repository]):
    """Serializer for repository listing and summary representations."""

    installation_id = serializers.IntegerField(source="installation.installation_id", read_only=True)

    class Meta:
        model = Repository
        fields = [
            "id",
            "github_repo_id",
            "installation_id",
            "name",
            "full_name",
            "owner_login",
            "owner_type",
            "description",
            "is_private",
            "is_fork",
            "is_archived",
            "default_branch",
            "language",
            "html_url",
            "is_active",
            "sync_status",
            "last_synced_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class RepositoryDetailSerializer(serializers.ModelSerializer[Repository]):
    """Detailed serializer for individual repository inspection."""

    installation = GitHubInstallationSerializer(read_only=True)

    class Meta:
        model = Repository
        fields = [
            "id",
            "github_repo_id",
            "installation",
            "name",
            "full_name",
            "owner_login",
            "owner_type",
            "description",
            "is_private",
            "is_fork",
            "is_archived",
            "default_branch",
            "language",
            "html_url",
            "clone_url",
            "ssh_url",
            "permissions",
            "is_active",
            "sync_status",
            "sync_error",
            "last_synced_at",
            "metadata",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class RepositorySyncRequestSerializer(serializers.Serializer):
    """Optional payload for requesting repository synchronization."""

    installation_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Optional specific GitHub installation ID to synchronize.",
    )


class RepositorySyncResponseSerializer(serializers.Serializer):
    """Response payload for repository synchronization results."""

    status = serializers.CharField(default="completed")
    total = serializers.IntegerField()
    added = serializers.IntegerField()
    updated = serializers.IntegerField()
    removed = serializers.IntegerField()
    installations_synced = serializers.IntegerField()
    synced_at = serializers.CharField()


class GitOperationSerializer(serializers.ModelSerializer[GitOperation]):
    """Serializer for reading Git operation audit records."""

    user_email = serializers.EmailField(source="user.email", read_only=True)
    repository_full_name = serializers.CharField(
        source="repository.full_name", read_only=True, default=None
    )

    class Meta:
        model = GitOperation
        fields = [
            "id",
            "user_email",
            "repository_id",
            "repository_full_name",
            "operation_type",
            "target_branch",
            "target_remote",
            "files",
            "status",
            "risk_level",
            "approval_status",
            "commit_sha",
            "commit_message",
            "error_message",
            "correlation_id",
            "metadata",
            "created_at",
            "completed_at",
        ]
        read_only_fields = fields


class GitOperationCreateSerializer(serializers.ModelSerializer[GitOperation]):
    """Serializer for recording a Git operation event from CLI."""

    repository_id = serializers.UUIDField(required=False, allow_null=True)

    class Meta:
        model = GitOperation
        fields = [
            "repository_id",
            "operation_type",
            "target_branch",
            "target_remote",
            "files",
            "status",
            "risk_level",
            "approval_status",
            "commit_sha",
            "commit_message",
            "error_message",
            "metadata",
        ]

    def create(self, validated_data: dict) -> GitOperation:
        user = self.context["request"].user
        repo_id = validated_data.pop("repository_id", None)
        repo = None
        if repo_id:
            repo = Repository.objects.filter(id=repo_id, owner=user).first()

        correlation_id = getattr(self.context["request"], "correlation_id", "")
        return GitOperation.objects.create(
            user=user,
            repository=repo,
            correlation_id=correlation_id,
            **validated_data,
        )


class PushTokenResponseSerializer(serializers.Serializer):
    """Response payload containing a short-lived push token."""

    token = serializers.CharField(help_text="Short-lived GitHub installation access token.")
    expires_at = serializers.DateTimeField(help_text="Token expiration timestamp.")
    repository = serializers.CharField(help_text="Target repository full slug.")


class PullRequestSerializer(serializers.ModelSerializer[PullRequest]):
    """Serializer for displaying persistent Pull Request records."""

    repository_full_name = serializers.CharField(source="repository.full_name", read_only=True)
    author_username = serializers.CharField(source="user.email", read_only=True)

    class Meta:
        model = PullRequest
        fields = [
            "id",
            "repository",
            "repository_full_name",
            "author_username",
            "github_pr_id",
            "number",
            "title",
            "body",
            "base_branch",
            "head_branch",
            "html_url",
            "state",
            "is_draft",
            "merged_at",
            "closed_at",
            "last_synced_at",
            "metadata",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class PullRequestPreviewRequestSerializer(serializers.Serializer):
    """Input payload for previewing a Pull Request."""

    head = serializers.CharField(required=True, max_length=255, help_text="Source head branch.")
    base = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Target base branch (default: repository default branch).",
    )


class PullRequestCreateSerializer(serializers.Serializer):
    """Input payload for publishing a Pull Request."""

    title = serializers.CharField(required=True, max_length=512, help_text="Pull request title.")
    head = serializers.CharField(required=True, max_length=255, help_text="Source head branch.")
    base = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Target base branch.",
    )
    body = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Markdown body description.",
    )
    draft = serializers.BooleanField(required=False, default=False, help_text="Publish as draft PR.")
    preview_fingerprint = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Bound preview fingerprint from preview endpoint.",
    )
    approved = serializers.BooleanField(required=True, help_text="Explicit developer confirmation.")

    def validate_approved(self, value: bool) -> bool:
        if not value:
            raise serializers.ValidationError("PR creation requires explicit developer approval.")
        return value


# ---------------------------------------------------------------------------
# Step 14: Repository Intelligence Serializers
# ---------------------------------------------------------------------------


class RepositoryIndexSerializer(serializers.ModelSerializer[RepositoryIndex]):
    """Serializer for repository intelligence indexing runs."""

    class Meta:
        model = RepositoryIndex
        fields = [
            "id",
            "repository_id",
            "status",
            "index_version",
            "commit_sha",
            "branch",
            "total_files",
            "indexed_files",
            "total_symbols",
            "total_chunks",
            "discovery_summary",
            "error_message",
            "correlation_id",
            "started_at",
            "completed_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class IndexedFileSerializer(serializers.ModelSerializer[IndexedFile]):
    """Serializer for repository indexed file records."""

    class Meta:
        model = IndexedFile
        fields = [
            "id",
            "path",
            "file_type",
            "language",
            "size_bytes",
            "content_hash",
            "is_binary",
            "is_generated",
            "is_excluded",
            "exclusion_reason",
            "last_indexed_at",
        ]
        read_only_fields = fields


class CodeSymbolSerializer(serializers.ModelSerializer[CodeSymbol]):
    """Serializer for extracted code symbols."""

    file_path = serializers.CharField(source="indexed_file.path", read_only=True)

    class Meta:
        model = CodeSymbol
        fields = [
            "id",
            "file_path",
            "name",
            "qualified_name",
            "kind",
            "start_line",
            "end_line",
            "docstring",
            "content_hash",
            "metadata",
        ]
        read_only_fields = fields


class CodeDependencySerializer(serializers.ModelSerializer[CodeDependency]):
    """Serializer for module dependencies."""

    source_path = serializers.CharField(source="source_file.path", read_only=True)
    target_path = serializers.CharField(source="target_file.path", read_only=True, default=None)

    class Meta:
        model = CodeDependency
        fields = [
            "id",
            "source_path",
            "target_path",
            "dependency_type",
            "source_symbol",
            "target_symbol",
            "target_module",
            "is_internal",
            "confidence",
        ]
        read_only_fields = fields


class CodeChunkSerializer(serializers.ModelSerializer[CodeChunk]):
    """Serializer for code chunks."""

    file_path = serializers.CharField(source="indexed_file.path", read_only=True)
    symbol_name = serializers.CharField(source="symbol.qualified_name", read_only=True, default=None)

    class Meta:
        model = CodeChunk
        fields = [
            "id",
            "file_path",
            "symbol_name",
            "chunk_type",
            "start_line",
            "end_line",
            "content",
            "content_hash",
            "language",
            "metadata",
        ]
        read_only_fields = fields


class RepositoryIntelligenceOverviewSerializer(serializers.Serializer):
    """Aggregate repository overview with structure, architecture layers, and statistics."""

    repository_id = serializers.UUIDField()
    repository_name = serializers.CharField()
    index_status = serializers.CharField()
    index_version = serializers.IntegerField()
    last_indexed_at = serializers.DateTimeField(allow_null=True)
    total_files = serializers.IntegerField()
    total_symbols = serializers.IntegerField()
    total_chunks = serializers.IntegerField()
    embedded_chunks = serializers.IntegerField(required=False, default=0)
    embedding_model = serializers.CharField(required=False, allow_blank=True, default="")
    embedding_dimensions = serializers.IntegerField(required=False, default=1536)
    error_message = serializers.CharField(required=False, allow_null=True, default=None)
    discovery_summary = serializers.DictField()
    architecture_layers = serializers.ListField(child=serializers.DictField())
    circular_dependencies = serializers.ListField(child=serializers.DictField())


class RepositorySearchRequestSerializer(serializers.Serializer):
    """Search query parameters for hybrid RAG retrieval."""

    q = serializers.CharField(required=True, min_length=1, max_length=512)
    type = serializers.ChoiceField(
        choices=["all", "symbol", "chunk", "function", "class", "method", "module"],
        required=False,
        default="all",
    )
    symbol_type = serializers.CharField(required=False, allow_blank=True, default="")
    mode = serializers.ChoiceField(
        choices=["hybrid", "semantic", "lexical"],
        required=False,
        default="hybrid",
    )
    path = serializers.CharField(required=False, allow_blank=True, default="")
    language = serializers.CharField(required=False, allow_blank=True, default="")
    limit = serializers.IntegerField(required=False, default=20, min_value=1, max_value=100)
    max_context_chars = serializers.IntegerField(
        required=False, default=24000, min_value=1000, max_value=100000
    )
    include_dependencies = serializers.BooleanField(required=False, default=False)

    def validate_q(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Search query 'q' cannot be empty or whitespace.")
        return cleaned


class InternalRepositorySearchRequestSerializer(serializers.Serializer):
    """Internal search request payload from Agent Runtime RAG nodes."""

    query = serializers.CharField(required=True, min_length=1, max_length=2000)
    query_vector = serializers.ListField(
        child=serializers.FloatField(),
        required=False,
        allow_null=True,
        default=None,
    )
    run_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    semantic_error = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, default=None
    )
    mode = serializers.ChoiceField(
        choices=["hybrid", "semantic", "lexical"],
        required=False,
        default="hybrid",
    )
    type = serializers.ChoiceField(
        choices=["all", "symbol", "chunk", "function", "class", "method", "module"],
        required=False,
        default="all",
    )
    symbol_type = serializers.CharField(required=False, allow_blank=True, default="")
    path = serializers.CharField(required=False, allow_blank=True, default="")
    language = serializers.CharField(required=False, allow_blank=True, default="")
    limit = serializers.IntegerField(required=False, default=12, min_value=1, max_value=100)
    max_context_chars = serializers.IntegerField(
        required=False, default=16000, min_value=1000, max_value=100000
    )
    include_dependencies = serializers.BooleanField(required=False, default=True)

    def validate_query(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Internal search query cannot be blank.")
        return cleaned


class RepositorySearchResultSerializer(serializers.Serializer):
    """Unified search hit item with hybrid RRF, semantic, and lexical evidence metadata."""

    id = serializers.CharField()
    chunk_id = serializers.CharField(required=False, allow_null=True, default=None)
    symbol_id = serializers.CharField(required=False, allow_null=True, default=None)
    result_type = serializers.CharField()  # 'symbol' or 'chunk'
    file_path = serializers.CharField()
    name = serializers.CharField(allow_blank=True, default="")
    qualified_name = serializers.CharField(required=False, allow_blank=True, default="")
    kind = serializers.CharField(allow_blank=True, default="")
    chunk_type = serializers.CharField(required=False, allow_blank=True, default="")
    start_line = serializers.IntegerField()
    end_line = serializers.IntegerField()
    snippet = serializers.CharField()
    score = serializers.FloatField(default=1.0)
    rrf_score = serializers.FloatField(required=False, allow_null=True, default=None)
    similarity_score = serializers.FloatField(required=False, allow_null=True, default=None)
    cosine_distance = serializers.FloatField(required=False, allow_null=True, default=None)
    fts_score = serializers.FloatField(required=False, allow_null=True, default=None)
    lexical_score = serializers.FloatField(required=False, allow_null=True, default=None)
    semantic_rank = serializers.IntegerField(required=False, allow_null=True, default=None)
    lexical_rank = serializers.IntegerField(required=False, allow_null=True, default=None)
    retrieval_source = serializers.CharField(required=False, allow_blank=True, default="hybrid")
    retrieval_sources = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    embedding_model = serializers.CharField(required=False, allow_blank=True, default="")
    language = serializers.CharField(allow_blank=True, default="")
    dependencies = serializers.DictField(required=False, default=dict)


class RepositoryImpactRequestSerializer(serializers.Serializer):
    """Input payload to analyze change blast radius impact."""

    file_path = serializers.CharField(required=False, allow_blank=True, default="")
    symbol = serializers.CharField(required=False, allow_blank=True, default="")
    max_depth = serializers.IntegerField(required=False, default=3, min_value=1, max_value=5)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs.get("file_path") and not attrs.get("symbol"):
            raise serializers.ValidationError("Either file_path or symbol must be provided.")
        return attrs


class RepositoryIndexTriggerSerializer(serializers.Serializer):
    """Input payload for triggering repository indexing."""

    reindex = serializers.BooleanField(required=False, default=False)
    force = serializers.BooleanField(required=False, default=False)
    inventory_complete = serializers.BooleanField(required=False, default=False)
    file_samples = serializers.ListField(child=serializers.DictField(), required=False, default=list)
    manifests = serializers.DictField(child=serializers.CharField(), required=False, default=dict)
    file_inventory = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    commit_sha = serializers.CharField(required=False, allow_blank=True, default="")
    branch = serializers.CharField(required=False, allow_blank=True, default="")





