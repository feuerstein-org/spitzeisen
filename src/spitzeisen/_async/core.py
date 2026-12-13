"""
The request core.

The HTTP client, retry semantics, pagination and validation live here. Everything
vendor-specific arrives as a `SpitzeisenOperationSpec` or a strategy object.

Documentation written neutrally in regards to async/sync since unasync generates
the sync counterpart.
"""

from __future__ import annotations

import asyncio
import functools
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Self, cast, overload

import structlog
from httpx2 import URL, AsyncClient, Response
from httpx2 import QueryParams as HttpxQueryParams
from httpx2 import TransportError as HttpxTransportError
from pydantic import BaseModel, TypeAdapter, ValidationError

from spitzeisen.exceptions import (
    HTTP_TOO_MANY_REQUESTS,
    HTTPError,
    MaxRetriesExceededError,
    NotFoundError,
    ResponseShapeError,
    TransportError,
    http_error_from_status,
)
from spitzeisen.models import UnknownEnumCounts, ValidationContext
from spitzeisen.params import QueryParams, SerializedQueryParam
from spitzeisen.strategies.retry import GiveUp, Retry

if TYPE_CHECKING:
    from spitzeisen._async.config import SpitzeisenConfig, ValidationMode
    from spitzeisen.operations import SpitzeisenOperationSpec
    from spitzeisen.strategies.pagination import JsonObject, JsonValue

logger = structlog.get_logger(__name__)


@functools.cache
def _list_adapter(model: type[BaseModel]) -> TypeAdapter[list[Any]]:
    """Build (and cache) a TypeAdapter that validates a whole list of Pydantic `model` instances."""
    return TypeAdapter(list[model])  # type: ignore[valid-type]


@functools.cache
def _input_adapter(annotation: Any) -> TypeAdapter[Any]:
    """Build and cache the adapter used by opt-in strict input validation."""
    return TypeAdapter(annotation)


def _log_unknown_enums(model: type[BaseModel], counts: UnknownEnumCounts) -> None:
    """Log one warning per new enum value, with how many kept records carry it."""
    for (field, value), count in counts.items():
        logger.warning("unknown_enum_value", model=model.__name__, field=field, value=value, count=count)


class SpitzeisenApi:
    """
    Shared transport, raw response helpers, and model validation for API clients.

    Subclasses describe *what* to call with a `SpitzeisenOperationSpec` and call the
    public request and collection helpers, they never touch the HTTP client or the limiter directly.
    """

    def __init__(self, config: SpitzeisenConfig) -> None:
        """Bind the shared configuration."""
        self.config = config
        self._apis: dict[type[SpitzeisenApi], SpitzeisenApi] = {}

    def api[ApiT: SpitzeisenApi](self, api_class: type[ApiT]) -> ApiT:
        """
        Return a cached API group sharing this client's config, connection, and limiter.

        Groups need only inherit this class and accept its config in their constructor.
        The root context owns the connection, accessing a group does not acquire another
        holder. A group may also be used as an independent context manager.
        """
        if api_class not in self._apis:
            self._apis[api_class] = api_class(self.config)
        return cast("ApiT", self._apis[api_class])

    async def __aenter__(self) -> Self:
        """Register as a holder of the shared HTTP client, nothing is opened until first use."""
        self.config.acquire()
        return self

    async def __aexit__(self, *args: object) -> None:
        """Close the HTTP client, unless another holder is still using it or the caller owns it."""
        client = self.config.release()
        if client is not None:
            await client.aclose()

    @property
    def _http_client(self) -> AsyncClient:
        """
        The shared HTTP client, built on first use.

        What spitzeisen builds, spitzeisen closes, a client supplied on the config is left open,
        because the caller may be sharing it with the rest of their process.
        """
        return self.config.get_http_client()

    async def get_json(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        not_found_ok: bool = False,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> JsonValue:
        """
        Fetch and decode the entire response body as any JSON value.

        Accepts any JSON value: object, array, string, number, boolean, or null,
        and returns its decoded Python representation. Use `get_object` when the result is a JSON object.

        HTTP 404 raises unless `not_found_ok=True`, in which case it returns None.
        A successful JSON null also returns None regardless of this flag. Other HTTP
        errors and invalid JSON still raise.

        Use `request` directly for response headers, status, text, or bytes. JSON parsing
        happens after HTTP handling and a parsing failure does not retry the request.
        """
        try:
            response = await self.request(
                operation_spec,
                params=params,
                headers=headers,
                path_params=path_params,
            )
        except NotFoundError:
            if not_found_ok:
                return None
            raise
        return cast("JsonValue", response.json())

    @overload
    async def get_object(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        result_key: str | None = None,
        not_found_ok: Literal[False] = False,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> JsonObject: ...

    @overload
    async def get_object(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        result_key: str | None = None,
        not_found_ok: bool = False,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> JsonObject | None: ...

    async def get_object(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        result_key: str | None = None,
        not_found_ok: bool = False,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> JsonObject | None:
        """
        Fetch a JSON object, optionally extracting it from a response envelope.

        Returns the JSON object as a Python `dict`. With `result_key=None`, the
        response body must be a JSON object. With `result_key` set, the body must
        be a JSON object containing that key, and the value under it must also
        be a JSON object, that value is returned.
        Missing keys raise ResponseShapeError.

        Unlike `get_json`, arrays, scalars, and JSON null raise ResponseShapeError,
        even when no `result_key` is provided.

        HTTP 404 raises unless `not_found_ok=True`, which returns None. This flag
        does not allow JSON null or other non-object values in successful responses.
        """
        # don't pass not_found_ok to get_json since otherwise for both 404 and empty response
        # we would return a ResponseShapeError.
        try:
            value = await self.get_json(
                operation_spec, not_found_ok=False, params=params, headers=headers, **path_params
            )
        except NotFoundError:
            if not_found_ok:
                return None
            raise
        if result_key is not None:
            if not isinstance(value, dict) or result_key not in value:
                msg = f"expected response envelope containing {result_key!r}"
                raise ResponseShapeError(msg)
            value = value[result_key]
        if not isinstance(value, dict):
            msg = "expected a response object"
            raise ResponseShapeError(msg)
        return value

    async def request(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | None = None,
        path_params: Mapping[str, str] | None = None,
    ) -> Response:
        """
        Sends an HTTP request according to the details in the `operation_spec`, returns an HTTP response.

        This is the lower-level alternative to `get_json`. Read `response.headers` and
        `response.status_code`, decode with `response.json()` or `response.text`, or use
        `response.content` for bytes.

        HTTP errors are raised before returning and retain their response body and headers.

        POST and PATCH are not retried by default. For other requests the config's `retry` strategy
        decides which failures are retried, how long to wait, and when to give up. The client config
        owns the usual request timeout and connection lifecycle.

        Returns:
            The httpx2 response after HTTP error handling, with its body buffered in memory.

        Raises:
            MaxRetriesExceededError: If the retry strategy gives up on a 429 response, or on a server delay
                longer than it allows.
            ServerError: If the retry strategy gives up on a 5xx response.
            TransportError: If a request fails at the transport level and is not retried again.
            HTTPError: For any other error status (AuthenticationError on 401/403,
                NotFoundError on 404), raised immediately when the retry strategy does not retry it.

        """
        if content is not None and not isinstance(cast("object", content), bytes):
            msg = "Request content must be replayable bytes"
            raise TypeError(msg)
        url = operation_spec.url(self.config.base_url, **(path_params or {}))
        request_params = list(params or [])
        request_headers = dict(headers or {})
        auth_params: dict[str, str] = {}
        self.config.auth.apply(request_headers, auth_params)
        request_params = [item for item in request_params if item.name not in auth_params]
        request_params.extend(SerializedQueryParam(name, value) for name, value in auth_params.items())
        httpx_params = URL(url).params.merge(HttpxQueryParams([(item.name, item.value) for item in request_params]))

        attempt = 0
        while True:
            try:
                async with self.config.limiter(operation_spec.cost):
                    client = self._http_client
                    request = client.build_request(
                        operation_spec.method,
                        url,
                        params=httpx_params,
                        headers=request_headers,
                        timeout=self.config.request_timeout,
                        content=content,
                    )
                    response = await client.send(request)
            # This only triggers for non HTTP errors essentially, 5xx are handled below
            except HttpxTransportError as exc:
                failure: Response | Exception = exc
                log_fields: dict[str, object] = {"reason": "transport", "error": str(exc)}
            else:
                if response.status_code < 400:  # noqa: PLR2004
                    return response
                failure = response
                log_fields = {"reason": "status", "status": response.status_code}

            decision = self.config.retry.next_attempt(attempt, failure) if operation_spec.can_retry else None
            if not isinstance(decision, Retry):
                _raise_failure(attempt, failure, decision)
            logger.warning(
                "request_retrying",
                url=url,
                attempt=attempt + 1,
                delay=decision.delay,
                delay_source=decision.source,
                **log_fields,
            )
            await asyncio.sleep(decision.delay)
            attempt += 1

    async def iter_records(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        params: QueryParams | None = None,
        max_results: int | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> AsyncIterator[JsonObject]:
        """
        Yield records across pages, following the operation's pagination strategy.

        Stops after `max_results` records (None means every record). Each page costs one
        limiter acquisition. HTTP 404 always raises, including after records were yielded.
        """
        async for records in self.iter_record_pages(
            operation_spec,
            params=params,
            max_results=max_results,
            headers=headers,
            **path_params,
        ):
            for record in records:
                yield record

    async def iter_record_pages(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        params: QueryParams | None = None,
        max_results: int | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> AsyncIterator[list[JsonObject]]:
        """
        Yield the records of each page as one list, following the operation's pagination strategy.

        Use it to process a large collection one page at a time, for example to validate or store
        each page before the next one is requested. Each list holds exactly the records of one
        response.

        Empty pages are skipped (yields nothing). Stops after `max_results` records (or all records if
        `max_results` is None). Each page costs one limiter acquisition. HTTP 404 always raises.
        """
        # TODO: Currently we always raise on a 404 - this might be an issue in the future if an API
        # indicates the end of pagination by returning a 404.
        if max_results is not None and max_results < 1:
            msg = f"max_results must be >= 1, got {max_results}"
            raise ValueError(msg)

        # Get first page
        current = operation_spec.pagination.first_params(list(params or []))
        yielded = 0
        while True:
            page = await self.get_json(
                operation_spec, not_found_ok=False, params=current, headers=headers, **path_params
            )
            records = operation_spec.pagination.records(page)
            batch = records if max_results is None else records[: max_results - yielded]
            if batch:
                yield batch
            yielded += len(batch)
            if max_results is not None and yielded >= max_results:
                return
            # The strategy decides what the next page needs, or if this was the final page returns None.
            next_params = operation_spec.pagination.next_params(page, records, current)
            if next_params is None:
                return
            current = list(next_params)

    @overload
    async def get_records(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        not_found_ok: Literal[False] = False,
        params: QueryParams | None = None,
        max_results: int | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> list[JsonObject]: ...

    @overload
    async def get_records(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        not_found_ok: bool = False,
        params: QueryParams | None = None,
        max_results: int | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> list[JsonObject] | None: ...

    async def get_records(
        self,
        operation_spec: SpitzeisenOperationSpec,
        *,
        not_found_ok: bool = False,
        params: QueryParams | None = None,
        max_results: int | None = None,
        headers: Mapping[str, str] | None = None,
        **path_params: str,
    ) -> list[JsonObject] | None:
        """
        Collect records across pages into a list of raw dicts, capped at `max_results`.

        HTTP 404 raises unless `not_found_ok=True` and it arrives before any records, in which
        case None is returned. A 404 after records arrived always raises. A successful empty
        collection returns an empty list. Other HTTP, JSON decoding, and response-shape errors raise.
        """
        collected: list[JsonObject] = []
        try:
            async for records in self.iter_record_pages(
                operation_spec,
                params=params,
                max_results=max_results,
                headers=headers,
                **path_params,
            ):
                collected.extend(records)
        except NotFoundError:
            if not_found_ok and not collected:
                return None
            raise
        return collected

    def _resolve_validation_mode(self, override: ValidationMode | None) -> ValidationMode:
        """Resolve the effective validation mode from a per-call override and the config default."""
        mode = override if override is not None else self.config.on_validation_error
        if mode not in {"raise", "skip"}:
            msg = f"Invalid validation mode: {mode!r}"
            raise ValueError(msg)
        return mode

    def _validation_context(self) -> ValidationContext:
        """Give `UnknownValue` fields this client's setting and a fresh counter for one validation."""
        return ValidationContext(allow_unknown_enums=self.config.allow_unknown_enums)

    def validate_input[InputT](self, value: InputT, annotation: Any) -> InputT:
        """Validate a supplied value unless `validate_inputs` is off. None means omitted and always passes."""
        if value is None or not self.config.validate_inputs:
            return value
        return cast("InputT", _input_adapter(annotation).validate_python(value, strict=True))

    @overload
    def validate_record[ModelT: BaseModel](
        self, record: JsonObject, model: type[ModelT], mode: Literal["raise"]
    ) -> ModelT: ...

    @overload
    def validate_record[ModelT: BaseModel](
        self, record: JsonObject, model: type[ModelT], mode: ValidationMode | None = None
    ) -> ModelT | None: ...

    def validate_record[ModelT: BaseModel](
        self, record: JsonObject, model: type[ModelT], mode: ValidationMode | None = None
    ) -> ModelT | None:
        """
        Validate one raw object, including nested fields, into a Pydantic model.

        `mode=None` uses the config's policy. "raise" propagates `ValidationError`,
        "skip" logs the error and returns None. A kept record logs one warning per new enum value.
        """
        mode = self._resolve_validation_mode(mode)
        counts: UnknownEnumCounts = Counter()
        parsed = self._validate_record(record, model, mode, counts)
        _log_unknown_enums(model, counts)
        return parsed

    # NOTE: This is used by validate_records to allow counting how many unknown enums occurred.
    def _validate_record[ModelT: BaseModel](
        self, record: JsonObject, model: type[ModelT], mode: ValidationMode, counts: UnknownEnumCounts
    ) -> ModelT | None:
        """Validate one record, adding its new enum values to `counts` only when it is kept."""
        context = self._validation_context()
        try:
            parsed = model.model_validate(record, context=context)
        except ValidationError as exc:
            if mode == "raise":
                raise
            logger.warning("dropping_invalid_record", model=model.__name__, errors=exc.errors())
            return None
        counts.update(context.unknown_enums)
        return parsed

    def validate_records[ModelT: BaseModel](
        self,
        records: list[JsonObject],
        model: type[ModelT],
        mode: ValidationMode | None = None,
    ) -> list[ModelT]:
        """
        Validate raw records into `model` instances, validating the whole list at once.

        `mode=None` uses the config's policy. With mode "raise", an invalid record raises
        `pydantic.ValidationError` aggregating every bad row by index. With mode "skip",
        we first try the same path as for "raise" but on failure we rerun the validation
        this time with individual items and log the failing ones. Each call logs one warning
        per new enum value among the kept records, with a count.
        """
        mode = self._resolve_validation_mode(mode)
        context = self._validation_context()
        counts = context.unknown_enums
        try:
            validated = cast("list[ModelT]", _list_adapter(model).validate_python(records, context=context))
        except ValidationError:
            if mode == "raise":
                raise
            # above we also counted records that may now be dropped, so start the count over.
            counts.clear()
            # Now validate each record individually
            parsed = [self._validate_record(record, model, "skip", counts) for record in records]
            validated = [item for item in parsed if item is not None]
        _log_unknown_enums(model, counts)
        return validated


def _raise_failure(attempt: int, failure: Response | Exception, decision: GiveUp | None) -> NoReturn:
    """Raise the error for a failure that is not retried again."""
    if isinstance(failure, Exception):
        raise TransportError(failure) from failure
    error = _error_of(failure)
    if decision is not None and (decision.retry_after is not None or failure.status_code == HTTP_TOO_MANY_REQUESTS):
        raise MaxRetriesExceededError(attempt, failure.status_code, decision.retry_after) from error
    raise error


def _error_of(response: Response) -> HTTPError:
    """Preserve the response independently of its media type or error envelope."""
    return http_error_from_status(
        response.status_code,
        _message_of(response),
        body=response.content,
        headers=response.headers,
    )


def _message_of(response: Response) -> str:
    """Best-effort error message from an error response, without letting decoding fail the call."""
    try:
        body = cast("JsonValue", response.json())
    except Exception:  # noqa: BLE001 - an unparseable error body must not mask the HTTP error
        return response.text
    if isinstance(body, dict):
        for key in ("message", "Message", "error", "detail"):
            value = body.get(key)
            if isinstance(value, str):
                return value
    return body if isinstance(body, str) else response.text
