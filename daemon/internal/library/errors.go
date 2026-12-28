package library

import (
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var defaultLibraryPolicy = policy.Default()

// APIError maps native library errors directly to the Python server's RequestError
// HTTP status codes and wire error codes.
type APIError struct {
	cause   error
	Status  int
	Code    string
	Message string
	Reason  string
	Path    string
}

func (e *APIError) Error() string {
	if e == nil {
		return ""
	}
	if e.Message != "" {
		return e.Message
	}
	return fmt.Sprintf("%d %s", e.Status, e.Code)
}

// AsAPIError extracts an *APIError from err if present.
func AsAPIError(err error) (*APIError, bool) {
	var ae *APIError
	if errors.As(err, &ae) {
		return ae, true
	}
	return nil, false
}

func errUsage(msg string) *APIError {
	return &APIError{Status: http.StatusBadRequest, Code: "usage", Message: msg}
}

func errPathNotAllowed(msg string) *APIError {
	if msg == "" {
		msg = "This location is not available."
	}
	return &APIError{Status: http.StatusForbidden, Code: "path_not_allowed", Message: msg}
}

func errLabFileProtected(name string) *APIError {
	notice := defaultLibraryPolicy.LabFileProtectedText()
	lowerNotice := "lab and original files are never deleted."
	if notice != "" {
		lowerNotice = strings.ToLower(notice[:1]) + notice[1:]
	}
	return &APIError{
		Status:  http.StatusForbidden,
		Code:    defaultLibraryPolicy.LabFileProtectedCode(),
		Message: fmt.Sprintf("Cannot delete %s: %s", name, lowerNotice),
	}
}

func errDestructiveDisabled() *APIError {
	return &APIError{
		Status:  http.StatusForbidden,
		Code:    defaultLibraryPolicy.DestructiveDisabledCode(),
		Message: "Deleting generated outputs requires enabling confirmed removals (serve --allow-destructive).",
	}
}

func errLibraryReadOnly(msg string) *APIError {
	return &APIError{Status: http.StatusForbidden, Code: "library_read_only", Message: msg}
}

func errNotFound(msg string) *APIError {
	return &APIError{Status: http.StatusNotFound, Code: "not_found", Message: msg}
}

func errLibraryChanged(msg string) *APIError {
	if msg == "" {
		msg = "The library changed. Refresh and review it again."
	}
	return &APIError{Status: http.StatusConflict, Code: "library_changed", Message: msg}
}

func errFileChanged() *APIError {
	return &APIError{
		Status:  http.StatusConflict,
		Code:    "file_changed",
		Message: "The genome file changed; choose it again.",
	}
}

func errFileUnlisted() *APIError {
	return &APIError{
		Status:  http.StatusConflict,
		Code:    "file_unlisted",
		Message: "Restore this file before adding it.",
	}
}

func errFileOnlineOnly(name string) *APIError {
	return &APIError{
		Status:  defaultLibraryPolicy.OnlineOnlyRefusalHTTPStatus(),
		Code:    defaultLibraryPolicy.OnlineOnlyRefusalCode(),
		Message: fmt.Sprintf("%s is stored online-only; make it available offline first.", name),
	}
}

func errOnlineOnly(msg string) *APIError {
	return &APIError{Status: http.StatusConflict, Code: "online_only", Message: msg}
}

func errConflict(msg string) *APIError {
	return &APIError{Status: http.StatusConflict, Code: "conflict", Message: msg}
}

func errEditLimit() *APIError {
	return errConflict("This library has reached its edit limit.")
}

func errLibraryTruncated() *APIError {
	return &APIError{
		Status:  http.StatusConflict,
		Code:    "library_truncated",
		Message: "Cannot delete generated outputs while the library scan is truncated.",
	}
}

func errProvenanceIncomplete(onlineOnly bool) *APIError {
	if onlineOnly {
		return &APIError{
			Status:  http.StatusConflict,
			Code:    "provenance_incomplete",
			Message: "Cannot delete generated outputs while a MyGenomes genome-config.toml is online-only; make it available offline first.",
		}
	}
	return &APIError{
		Status:  http.StatusConflict,
		Code:    "provenance_incomplete",
		Message: "Cannot delete generated outputs while MyGenomes catalog discovery is incomplete.",
	}
}

func errDeleteFailed(name string, cause error) *APIError {
	return &APIError{
		Status:  http.StatusInternalServerError,
		Code:    "delete_failed",
		Message: fmt.Sprintf("Could not delete %s: %v", name, cause),
	}
}

func errCatalogSaveFailed(folder string, cause error) *APIError {
	return &APIError{
		Status:  http.StatusInternalServerError,
		Code:    "catalog_save_failed",
		Message: fmt.Sprintf("Could not save %s in %s: %v", GenomeConfigFileName, folder, cause),
	}
}

func errRegistrySaveFailed(cause error) *APIError {
	return &APIError{
		Status:  http.StatusInternalServerError,
		Code:    "registry_save_failed",
		Message: fmt.Sprintf("Could not save library state: %v", cause),
	}
}

// Unwrap preserves filesystem causes for saved-entry diagnostics without changing wire errors.
func (e *APIError) Unwrap() error { return e.cause }
func errBrowseIO(cause error) *APIError {
	e := errPathNotAllowed("This location is not available.")
	e.cause = cause
	return e
}
