"""Terminology Service implementations.

This module provides the TerminologyService protocol and implementations
for validating codes against value sets and performing terminology operations.
"""

import contextlib
import json
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from types import TracebackType
from typing import Any

import httpx2

from ...ingest import ResourceInput, as_resource_dict
from .membership import in_document
from .models import (
    MemberOfRequest,
    MemberOfResponse,
    SubsumesRequest,
    SubsumesResponse,
    ValidateCodeRequest,
    ValidateCodeResponse,
    ValueSet,
)


class TerminologyServiceError(Exception):
    """A terminology question that got no answer, which is a different thing from the answer no."""


class TerminologyService(ABC):
    """Abstract base class for terminology services.

    Provides methods for validating codes against value sets,
    checking code membership, and subsumption testing.
    """

    @abstractmethod
    def validate_code(self, request: ValidateCodeRequest) -> ValidateCodeResponse:
        """Validate a code against a value set.

        Args:
            request: Validation request containing code and value set

        Returns:
            Validation result indicating if the code is valid
        """
        pass

    @abstractmethod
    def member_of(self, request: MemberOfRequest) -> MemberOfResponse:
        """Check if a code is a member of a value set.

        Args:
            request: Membership check request

        Returns:
            Result indicating if code is in the value set
        """
        pass

    @abstractmethod
    def subsumes(self, request: SubsumesRequest) -> SubsumesResponse:
        """Check if one code subsumes another.

        Args:
            request: Subsumption check request

        Returns:
            Subsumption relationship result
        """
        pass

    @abstractmethod
    def get_value_set(self, url: str, version: str | None = None) -> ValueSet | None:
        """Get a value set by URL.

        Args:
            url: ValueSet canonical URL
            version: Optional version

        Returns:
            ValueSet if found, None otherwise
        """
        pass


class InMemoryTerminologyService(TerminologyService):
    """In-memory terminology service for testing and development.

    Stores value sets and code systems in memory and provides
    basic validation operations without external dependencies.
    """

    def __init__(self) -> None:
        self._value_sets: dict[str, ValueSet] = {}
        self._documents: dict[str, dict[str, Any]] = {}

    def add_value_set(self, value_set: ValueSet) -> None:
        """Add a value set to the service.

        Args:
            value_set: ValueSet to add
        """
        if value_set.url:
            document = value_set.model_dump(exclude_none=True)
            self._value_sets[value_set.url] = value_set
            self._documents[value_set.url] = document
            # If version provided, also index by url|version
            if value_set.version:
                self._value_sets[f"{value_set.url}|{value_set.version}"] = value_set
                self._documents[f"{value_set.url}|{value_set.version}"] = document

    def add_code_system(self, code_system: ResourceInput) -> None:
        """Add a CodeSystem, which is what a value set that includes the whole system is answered from.

        Args:
            code_system: CodeSystem as a dictionary or a model
        """
        document = as_resource_dict(code_system) or {}
        if document.get("resourceType") != "CodeSystem" or not document.get("url"):
            raise ValueError("Expected a CodeSystem with a url")
        self._documents[document["url"]] = document
        if document.get("version"):
            self._documents[f"{document['url']}|{document['version']}"] = document

    def add_value_set_from_json(self, json_data: ResourceInput) -> None:
        """Add a value set given as a wire dict or a pydantic model of any R4 ValueSet shape.

        Args:
            json_data: ValueSet as a dictionary or a model
        """
        value_set = ValueSet.model_validate(as_resource_dict(json_data))
        self.add_value_set(value_set)

    def load_value_set_file(self, path: Path | str) -> None:
        """Load a value set from a JSON file.

        Args:
            path: Path to ValueSet JSON file
        """
        path = Path(path)
        if path.exists():
            with open(path) as f:
                data = json.load(f)
                self.add_value_set_from_json(data)

    def load_value_sets_from_directory(self, directory: Path | str) -> int:
        """Load all value sets from a directory.

        Args:
            directory: Directory containing ValueSet JSON files

        Returns:
            Number of value sets loaded
        """
        directory = Path(directory)
        count = 0
        if directory.exists() and directory.is_dir():
            for file_path in directory.glob("*.json"):
                # Skip invalid files.
                with contextlib.suppress(Exception):
                    self.load_value_set_file(file_path)
                    count += 1
        return count

    def get_value_set(self, url: str, version: str | None = None) -> ValueSet | None:
        """Get a value set by URL."""
        if version:
            key = f"{url}|{version}"
            if key in self._value_sets:
                return self._value_sets[key]
        return self._value_sets.get(url)

    def validate_code(self, request: ValidateCodeRequest) -> ValidateCodeResponse:
        """Validate a code against a value set.

        Raises:
            TerminologyServiceError: The value set is not loaded, or includes something that is not
        """
        if request.valueSet:
            document: Mapping[str, Any] | None = request.valueSet.model_dump(exclude_none=True)
        else:
            document = self._documents.get(request.url or "")
        if document is None or document.get("resourceType") != "ValueSet":
            raise TerminologyServiceError(f"Value set {request.url} is not loaded")

        if request.codeableConcept and request.codeableConcept.coding:
            undecided = False
            for coding in request.codeableConcept.coding:
                if not coding.system or not coding.code:
                    continue
                verdict = in_document(self._documents.get, document, coding.system, coding.code)
                if verdict:
                    return ValidateCodeResponse(result=True, display=coding.display)
                undecided = undecided or verdict is None
            if undecided:
                raise self._undecided(document)
            return ValidateCodeResponse(result=False, message="None of the codings are in the value set")

        code, system, display = request.code, request.system, request.display
        if request.coding:
            code = request.coding.code or code
            system = request.coding.system or system
            display = request.coding.display or display
        if not code:
            return ValidateCodeResponse(result=False, message="No code provided")

        verdict = in_document(self._documents.get, document, system or None, code)
        if verdict is None:
            raise self._undecided(document)
        if verdict:
            return ValidateCodeResponse(result=True, display=display)
        return ValidateCodeResponse(result=False, message=f"Code '{code}' not found in value set")

    @staticmethod
    def _undecided(document: Mapping[str, Any]) -> TerminologyServiceError:
        """The error for a value set that includes something this service does not hold."""
        return TerminologyServiceError(
            f"Value set {document.get('url')} includes a code system, a filter or a value set that is not loaded"
        )

    def member_of(self, request: MemberOfRequest) -> MemberOfResponse:
        """Check if a code is a member of a value set.

        Raises:
            TerminologyServiceError: The value set is not loaded, or includes something that is not
        """
        answer = self.validate_code(
            ValidateCodeRequest(url=request.valueSetUrl, code=request.code, system=request.system)
        )
        return MemberOfResponse(
            result=answer.result,
            valueSetUrl=request.valueSetUrl,
            code=request.code,
            system=request.system,
        )

    def subsumes(self, request: SubsumesRequest) -> SubsumesResponse:
        """Check subsumption between codes.

        Note: This basic implementation only checks equivalence.
        Full subsumption requires hierarchical code system data.
        """
        if request.codeA == request.codeB:
            return SubsumesResponse(outcome="equivalent")

        # Without hierarchical data, we can only check equivalence
        return SubsumesResponse(outcome="not-subsumed")


class FHIRTerminologyService(TerminologyService):
    """Terminology service that delegates to an external FHIR server.

    Proxies terminology operations to a FHIR terminology server over a synchronous
    `httpx2.Client`. The client is synchronous because the terminology protocol the
    evaluator drives is synchronous: `TerminologyService` is called from inside FHIRPath
    and CQL evaluation, which has no await point to suspend on. This is the documented
    exception to the workspace's async-everywhere rule.

    One client is held per instance and reused across operations. Call `close()`, or scope
    the service with `with`, to release the connection pool.
    """

    def __init__(self, base_url: str, headers: dict[str, str] | None = None) -> None:
        """Initialize the FHIR terminology service.

        Args:
            base_url: Base URL of the FHIR terminology server
            headers: Optional HTTP headers for authentication
        """
        self.base_url = base_url.rstrip("/")
        self.headers = headers or {}
        self._client = httpx2.Client(
            base_url=self.base_url,
            headers={
                "Content-Type": "application/fhir+json",
                "Accept": "application/fhir+json",
                **self.headers,
            },
            timeout=30.0,
        )

    def close(self) -> None:
        """Close the underlying HTTP client and its connection pool."""
        self._client.close()

    def __enter__(self) -> "FHIRTerminologyService":
        """Enter a scope that closes the HTTP client on exit."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the HTTP client without suppressing anything raised in the scope."""
        self.close()

    def _make_request(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Make an HTTP request to the FHIR server.

        Args:
            method: HTTP method (GET, POST)
            path: Request path
            data: Optional request body
            params: Query parameters, encoded by the client

        Returns:
            Response JSON

        Raises:
            TerminologyServiceError: The server cannot be reached, refuses, or answers with no JSON object
        """
        try:
            # `json=None` sends no body at all, so an absent or empty payload stays a bodiless request.
            response = self._client.request(method, path, json=data or None, params=params)
            response.raise_for_status()
            # FHIR server responses are decoded at the JSON boundary and validated by the caller
            payload = json.loads(response.content.decode("utf-8"))
        except (httpx2.HTTPError, ValueError) as error:
            raise TerminologyServiceError(f"{self.base_url}{path} gave no answer: {error}") from error
        if not isinstance(payload, dict):
            raise TerminologyServiceError(f"{self.base_url}{path} answered with no FHIR resource")
        return payload

    def validate_code(self, request: ValidateCodeRequest) -> ValidateCodeResponse:
        """Validate code via FHIR server.

        Raises:
            TerminologyServiceError: The server gives no answer
        """
        stated = {"url": request.url, "code": request.code, "system": request.system}
        path = "/ValueSet/$validate-code"
        answer = self._make_request("GET", path, params={name: value for name, value in stated.items() if value})
        held = {parameter.get("name"): parameter for parameter in answer.get("parameter", [])}
        result = held.get("result", {}).get("valueBoolean")
        if not isinstance(result, bool):
            raise TerminologyServiceError(f"{self.base_url}{path} answered without a result")
        return ValidateCodeResponse(
            result=result,
            message=held.get("message", {}).get("valueString"),
            display=held.get("display", {}).get("valueString"),
        )

    def member_of(self, request: MemberOfRequest) -> MemberOfResponse:
        """Check membership via FHIR server."""
        validate_request = ValidateCodeRequest(
            url=request.valueSetUrl,
            code=request.code,
            system=request.system,
        )
        validate_result = self.validate_code(validate_request)

        return MemberOfResponse(
            result=validate_result.result,
            valueSetUrl=request.valueSetUrl,
            code=request.code,
            system=request.system,
        )

    def subsumes(self, request: SubsumesRequest) -> SubsumesResponse:
        """Check subsumption via FHIR server.

        Raises:
            TerminologyServiceError: The server gives no answer
        """
        params = {"codeA": request.codeA, "codeB": request.codeB, "system": request.system}
        if request.version:
            params["version"] = request.version
        path = "/CodeSystem/$subsumes"
        answer = self._make_request("GET", path, params=params)
        for parameter in answer.get("parameter", []):
            if parameter.get("name") == "outcome" and parameter.get("valueCode"):
                return SubsumesResponse(outcome=parameter["valueCode"])
        raise TerminologyServiceError(f"{self.base_url}{path} answered without an outcome")

    def get_value_set(self, url: str, version: str | None = None) -> ValueSet | None:
        """Get value set from FHIR server, None when the server holds none under the url.

        Raises:
            TerminologyServiceError: The server gives no answer
        """
        params = {"url": url}
        if version:
            params["version"] = version
        answer = self._make_request("GET", "/ValueSet", params=params)
        for entry in answer.get("entry") or []:
            if "resource" in entry:
                return ValueSet.model_validate(entry["resource"])
        return None
