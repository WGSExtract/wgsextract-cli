package library

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const singletsFolderName = "Microarray Singlets"

var (
	libraryVersionRe   = regexp.MustCompile(`^[a-f0-9]{64}$`)
	personIDRe         = regexp.MustCompile(`^(?:[a-f0-9]{32}|[a-f0-9]{64})$`)
	fileIDRe           = regexp.MustCompile(`^[a-f0-9]{64}$`)
	unsafeFolderNameRe = regexp.MustCompile(`[<>:"/\\|?*\x00-\x1f]+`)
	multiSpaceRe       = regexp.MustCompile(`\s+`)
)

// Request structs for native Go library mutations.

type CreatePersonRequest struct {
	Version      string
	Name         string
	Note         string
	Relationship string
}

type EditPersonRequest struct {
	Version         string
	Name            string
	Note            string
	HasNote         bool
	Relationship    string
	HasRelationship bool
	FirstTested     string
	HasFirstTested  bool
}

type RemovePersonRequest struct {
	Version       string
	Confirmed     bool
	DeleteOutputs bool
	DeleteFileIDs []string
}

type SetPrimaryRequest struct {
	Version    string
	FileID     string
	MateFileID string
}

type SetVisibilityBatchRequest struct {
	Version   string
	Confirmed bool
	Listed    bool
	FileIDs   []string
}

type SetFileOriginsRequest struct {
	Version string
	Origin  Origin
	FileIDs []string
}

type MoveFilePersonRequest struct {
	Version  string
	PersonID string
	Name     string
}

type RegisterRequest struct {
	Version     string
	FileVersion string
	Root        string
	Path        string
	PersonID    string
	Name        string
}

type SetFileFactsRequest struct {
	Version  string
	Sex      *string
	Platform *string
}

// Validation helpers.

func validLibraryVersion(v string) bool {
	return libraryVersionRe.MatchString(v)
}

func isPrintableSingleLine(s string) bool {
	for _, r := range s {
		if !unicode.IsPrint(r) {
			return false
		}
	}
	return true
}

func validateFileIDs(ids []string) error {
	if len(ids) == 0 || len(ids) > MaxFiles {
		return errUsage("Expected a unique list of library file IDs.")
	}
	seen := make(map[string]struct{}, len(ids))
	for _, id := range ids {
		if !fileIDRe.MatchString(id) {
			return errUsage("Expected a unique list of library file IDs.")
		}
		if _, dup := seen[id]; dup {
			return errUsage("Expected a unique list of library file IDs.")
		}
		seen[id] = struct{}{}
	}
	return nil
}

func validatePersonNameAndMeta(name, note string, hasRel bool, rel string, hasFT bool, ft string) (cleanName, cleanNote, cleanRel, cleanFT string, err error) {
	if strings.TrimSpace(name) == "" || len(name) > 120 || !isPrintableSingleLine(name) ||
		len(note) > 500 || (note != "" && !isPrintableSingleLine(note)) {
		return "", "", "", "", errUsage("Enter a name and a single-line note (optional).")
	}
	cleanName = strings.TrimSpace(name)
	cleanNote = strings.TrimSpace(note)
	if hasRel {
		if len(rel) > 60 || (rel != "" && !isPrintableSingleLine(rel)) {
			return "", "", "", "", errUsage("Enter a short, single-line relationship (optional).")
		}
		cleanRel = strings.TrimSpace(rel)
	}
	if hasFT {
		if len(ft) > 60 || (ft != "" && !isPrintableSingleLine(ft)) {
			return "", "", "", "", errUsage("Enter a short, single-line first-tested date (optional).")
		}
		cleanFT = strings.TrimSpace(ft)
	}
	return cleanName, cleanNote, cleanRel, cleanFT, nil
}

func newHexToken16() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func findPerson(lib *Library, personID string) *LibraryPerson {
	if lib == nil {
		return nil
	}
	for i := range lib.People {
		if lib.People[i].ID == personID {
			return &lib.People[i]
		}
	}
	return nil
}

func kindToCatalogRole(kind FileKind) string {
	switch kind {
	case KindBAM, KindCRAM:
		return "alignment"
	case KindVCF, KindGVCF:
		return "vcf"
	case KindFASTQ:
		return "fastq"
	case KindRAW:
		return "microarray"
	case KindCFASTA, KindHFASTA:
		return "fasta"
	default:
		return "other"
	}
}

func primarySlotForFile(kind FileKind, filePath string) string {
	switch kind {
	case KindBAM, KindCRAM:
		return "alignment"
	case KindVCF, KindGVCF:
		return "vcf"
	case KindFASTQ:
		role, _, _ := readNameParts(filePath)
		if role == "r2" {
			return "fastq_r2"
		}
		return "fastq_r1"

	default:
		return ""
	}
}

func fastqMateSlot(slot string) string {
	switch slot {
	case "fastq_r1":
		return "fastq_r2"
	case "fastq_r2":
		return "fastq_r1"
	default:
		return ""
	}
}

func safeEntryFolderName(name, kind string) string {
	cleaned := unsafeFolderNameRe.ReplaceAllString(name, " ")
	cleaned = strings.Trim(cleaned, " .")
	cleaned = multiSpaceRe.ReplaceAllString(cleaned, " ")
	if len(cleaned) > 80 {
		end := 80
		for end > 0 && !utf8.RuneStart(cleaned[end]) {
			end--
		}
		cleaned = cleaned[:end]
	}
	cleaned = strings.TrimRight(cleaned, " .")
	if cleaned == "" {
		cleaned = "Genome"
	}
	if kind == "genome" && cleaned == singletsFolderName {
		cleaned += " (genome)"
	}
	return cleaned
}

func createMyGenomesEntryWithLegacyIDConfined(
	ctx context.Context,
	myGenomesRoot string,
	name, kind, note, relationship, firstTested, legacyPersonID string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*MyGenomesEntry, error) {
	if kind != "genome" && kind != "microarray" {
		kind = "genome"
	}
	if err := ensureLocalDirNoFollow(myGenomesRoot); err != nil {
		if errors.Is(err, confined.ErrSymlink) {
			return nil, errPathNotAllowed("Refusing to create a My Genomes entry through a symbolic link.")
		}
		return nil, errCatalogSaveFailed(myGenomesRoot, err)
	}
	parentDir := myGenomesRoot
	if kind == "microarray" {
		parentDir = filepath.Join(myGenomesRoot, singletsFolderName)
		if err := ensureLocalDirNoFollow(parentDir); err != nil {
			if errors.Is(err, confined.ErrSymlink) {
				return nil, errPathNotAllowed("Refusing to create a My Genomes entry through a symbolic link.")
			}
			return nil, errCatalogSaveFailed(parentDir, err)
		}
	}

	parentFD, err := confined.OpenDirNoFollow(parentDir)
	if err != nil {
		if errors.Is(err, confined.ErrSymlink) {
			return nil, errPathNotAllowed("Refusing to create a My Genomes entry through a symbolic link.")
		}
		return nil, errCatalogSaveFailed(parentDir, err)
	}
	defer parentFD.Close()

	base := safeEntryFolderName(name, kind)
	folderName := base
	var createdFolder string
	for num := 1; num <= 1000; num++ {
		if num > 1 {
			folderName = fmt.Sprintf("%s %d", base, num)
		}
		err := confined.MkdirChildNoFollow(parentFD, folderName, 0o700)
		if err == nil {
			createdFolder = filepath.Join(parentDir, folderName)
			break
		}
		if errors.Is(err, os.ErrExist) {
			continue
		}
		return nil, errCatalogSaveFailed(parentDir, err)
	}
	if createdFolder == "" {
		return nil, errConflict("Could not allocate a unique folder name for this person.")
	}

	rawDoc := map[string]any{}
	if legacyPersonID != "" {
		rawDoc["entry"] = map[string]any{"legacy_person_id": legacyPersonID}
	}
	entry := &MyGenomesEntry{
		Folder:           createdFolder,
		Name:             strings.TrimSpace(name),
		Kind:             kind,
		Created:          time.Now().UTC().Format("2006-01-02T15:04:05Z"),
		Note:             note,
		Relationship:     relationship,
		FirstTested:      firstTested,
		PrimaryBySlot:    map[string]string{},
		PrimaryByPathKey: map[string]string{},
		OriginByPathKey:  map[string]Origin{},
		ExcludedPathKeys: map[string]struct{}{},
		Raw:              rawDoc,
	}
	if err := WriteGenomeConfigConfined(ctx, entry, isOnlineOnly); err != nil {
		_ = confined.RemoveDirChildNoFollow(parentFD, folderName)
		return nil, err
	}
	return entry, nil
}

func addFileToEntry(entry *MyGenomesEntry, rec CatalogFileRecord) {
	pk := PathKey(rec.Path)
	found := false
	for i := range entry.Files {
		if PathKey(entry.Files[i].Path) == pk {
			entry.Files[i].Origin = rec.Origin
			entry.Files[i].Hidden = rec.Hidden
			if rec.Role != "" {
				entry.Files[i].Role = rec.Role
			}
			if rec.User {
				entry.Files[i].User = true
			}
			found = true
			break
		}
	}
	if !found {
		entry.Files = append(entry.Files, rec)
	}
	entry.OriginByPathKey[pk] = rec.Origin
	// Remove from excluded if re-added inside folder.
	if isPathWithinRoot(rec.Path, entry.Folder) && rec.Path != entry.Folder {
		if rel, err := filepath.Rel(entry.Folder, rec.Path); err == nil {
			relSlash := filepath.ToSlash(rel)
			filtered := entry.Excluded[:0]
			for _, ex := range entry.Excluded {
				if ex != relSlash {
					filtered = append(filtered, ex)
				}
			}
			entry.Excluded = filtered
			delete(entry.ExcludedPathKeys, pk)
		}
	}
	// Auto-populate primary slot if unset.
	slot := primarySlotForRoleAndPath(rec.Role, rec.Path)
	if slot != "" && !isReadSlot(slot) && !rec.Hidden {
		if _, exists := entry.PrimaryBySlot[slot]; !exists {
			entry.PrimaryBySlot[slot] = rec.Path
			entry.PrimaryByPathKey[pk] = slot
		}
	}
}

func primarySlotForRoleAndPath(role, filePath string) string {
	switch role {
	case "alignment":
		return "alignment"
	case "vcf":
		return "vcf"
	case "fastq":
		return primarySlotForFile(KindFASTQ, filePath)
	default:
		return ""
	}
}

func removeFilesFromEntry(entry *MyGenomesEntry, paths []string) bool {
	return removeFilesFromEntryOpt(entry, paths, false)
}

func removeFilesFromEntryOpt(entry *MyGenomesEntry, paths []string, markExcluded bool) bool {
	if entry == nil || len(paths) == 0 {
		return false
	}
	delKeys := make(map[string]struct{}, len(paths))
	for _, p := range paths {
		delKeys[PathKey(p)] = struct{}{}
	}
	changed := false
	kept := make([]CatalogFileRecord, 0, len(entry.Files))
	for _, cf := range entry.Files {
		if _, rm := delKeys[PathKey(cf.Path)]; rm {
			changed = true
			continue
		}
		kept = append(kept, cf)
	}
	if changed {
		entry.Files = kept
	}
	for slot, target := range entry.PrimaryBySlot {
		if _, rm := delKeys[PathKey(target)]; rm {
			delete(entry.PrimaryBySlot, slot)
			delete(entry.Raw, slot)
			delete(entry.PrimaryByPathKey, PathKey(target))
			changed = true
		}
	}
	if markExcluded {
		for _, p := range paths {
			if isPathWithinRoot(p, entry.Folder) && p != entry.Folder {
				if rel, err := filepath.Rel(entry.Folder, p); err == nil {
					relSlash := filepath.ToSlash(rel)
					exists := false
					for _, ex := range entry.Excluded {
						if ex == relSlash {
							exists = true
							break
						}
					}
					if !exists {
						entry.Excluded = append(entry.Excluded, relSlash)
						entry.ExcludedPathKeys[PathKey(p)] = struct{}{}
						changed = true
					}
				}
			}
		}
	}
	// Rebuild OriginByPathKey from remaining files.
	entry.OriginByPathKey = make(map[string]Origin, len(entry.Files))
	for _, cf := range entry.Files {
		pk := PathKey(cf.Path)
		if existing, has := entry.OriginByPathKey[pk]; !has || existing != OriginLab {
			entry.OriginByPathKey[pk] = cf.Origin
		}
	}
	return changed
}

func dropFileFromAllRegistryPrimaries(fileID string, reg *RegistryFile) {
	if reg == nil {
		return
	}
	for pid, edit := range reg.People {
		if len(edit.Primary) == 0 {
			continue
		}
		changed := false
		for slot, fid := range edit.Primary {
			if fid == fileID {
				delete(edit.Primary, slot)
				changed = true
			}
		}

		if changed {
			reg.People[pid] = edit
		}
	}
}

func requireWritableCatalog(inv *mutationInventory, folder string, ov *MyGenomesEntry, action string) error {
	if folder != "" {
		if online, unreadable := inv.unreadableCatalogs[folder]; unreadable {
			if online {
				return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before %s.", GenomeConfigFileName, folder, action))
			}
			return errConflict(fmt.Sprintf("This person's %s is unreadable; fix it before %s.", GenomeConfigFileName, action))
		}
	}
	if ov != nil {
		if ov.ConfigOnlineOnly {
			return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before %s.", GenomeConfigFileName, ov.Folder, action))
		}
		if ov.Malformed {
			return errConflict(fmt.Sprintf("This person's %s is unreadable; fix it before %s.", GenomeConfigFileName, action))
		}
	}
	return nil
}

func checkEnclosingUnreadableCatalogs(inv *mutationInventory, loc, action string) error {
	for folder, online := range inv.unreadableCatalogs {
		if isPathWithinRoot(loc, folder) && loc != folder {
			if online {
				return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before %s.", GenomeConfigFileName, folder, action))
			}
			return errConflict(fmt.Sprintf("This person's %s is unreadable; fix it before %s.", GenomeConfigFileName, action))
		}
	}
	return nil
}

func (inv *mutationInventory) writeRegistry(ctx context.Context) error {
	if inv.ownershipTransferred && ctx != nil {
		ctx = context.WithoutCancel(ctx)
	}
	stamp, err := inv.removalLocks.writeRegistryFileConfined(ctx, inv.opts.RegistryPath, inv.reg, inv.regStamp, inv.regLoadedRevision, inv.isOnlineOnly)
	if err == nil {
		inv.regStamp, inv.regLoadedRevision = stamp, inv.reg.Revision
	}
	return err
}

// A saved receipt retains the reviewed inventory token when no fresh scan is
// available. RefreshRequired distinguishes it from a token for the new state.
func mutationReceiptVersion(fresh, reviewed string) string {
	if fresh == "" {
		return reviewed
	}
	return fresh
}

func (s *Service) commitRegistryAndRescanLocked(ctx context.Context, inv *mutationInventory, requireRegistry bool) (string, error) {
	return s.commitAndRefreshLocked(ctx, ctx, inv, requireRegistry)
}

func (s *Service) commitAndRefreshLocked(ctx, refreshCtx context.Context, inv *mutationInventory, requireRegistry bool) (string, error) {
	if strings.TrimSpace(inv.opts.RegistryPath) == "" {
		if requireRegistry {
			return "", errLibraryReadOnly("Library edits require a configured library state path.")
		}
	} else {
		inv.reg.Registration = nil
		inv.reg.Revision = newHexToken16()
		if err := inv.writeRegistry(ctx); err != nil {
			err = inv.rollbackCatalogs(ctx, err)
			_ = s.invalidateCacheDurable()
			return "", err
		}
	}
	// The revision is durable. Neither refresh nor replay-receipt failures undo it.
	inv.catalogWrites = nil
	if ierr := s.invalidateCacheDurable(); ierr != nil {
		return "", nil
	}
	// A cancellation during the catalog transfer must not strand the edit
	// without its receipt. Never carry a write deadline into the fresh scan.
	if inv.ownershipTransferred && refreshCtx != nil {
		refreshCtx = context.WithoutCancel(refreshCtx)
	}
	fresh, err := s.scanForMutationLocked(refreshCtx)
	if err != nil {
		// The guarded write committed. No fresh version exists; callers return
		// a saved receipt that requires a read, never a replay of the mutation.
		return "", nil
	}
	return fresh.lib.Version, nil
}

// CreatePerson implements POST /v1/library/people.
func (s *Service) CreatePerson(ctx context.Context, req CreatePersonRequest) (*LibraryPersonCreated, error) {
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and edit fields.")
	}
	name, note, rel, _, err := validatePersonNameAndMeta(req.Name, req.Note, req.Relationship != "", req.Relationship, false, "")
	if err != nil {
		return nil, err
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}

	if inv.normMG != "" {
		entry, cerr := inv.createCatalog(ctx, name, "genome", note, rel)
		if cerr != nil {
			return nil, cerr
		}
		newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, false)
		if verr != nil {
			return nil, verr
		}
		return &LibraryPersonCreated{
			PersonID:        PathID(entry.Folder),
			Version:         mutationReceiptVersion(newVersion, inv.lib.Version),
			RefreshRequired: newVersion == "",
		}, nil
	}

	if strings.TrimSpace(inv.opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}
	if len(inv.reg.People) >= MaxRegistryRecords {
		return nil, errEditLimit()
	}
	personID := newHexToken16()
	inv.reg.People[personID] = RegistryPerson{
		Name:         name,
		Note:         note,
		Relationship: rel,
		Created:      true,
	}
	newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, true)
	if verr != nil {
		return nil, verr
	}
	return &LibraryPersonCreated{
		PersonID:        personID,
		Version:         mutationReceiptVersion(newVersion, inv.lib.Version),
		RefreshRequired: newVersion == "",
	}, nil
}

// EditPerson implements POST /v1/library/people/{id} (and PATCH /v1/library/people/{id}).
func (s *Service) EditPerson(ctx context.Context, personID string, req EditPersonRequest) (*LibraryRevision, error) {
	if !personIDRe.MatchString(personID) {
		return nil, errNotFound("This person is no longer available.")
	}
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and edit fields.")
	}
	name, note, rel, ft, err := validatePersonNameAndMeta(
		req.Name, req.Note, req.HasRelationship, req.Relationship, req.HasFirstTested, req.FirstTested,
	)
	if err != nil {
		return nil, err
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}
	existingPerson := findPerson(inv.lib, personID)
	if existingPerson == nil {
		return nil, errNotFound("This person is no longer available.")
	}

	// If this person corresponds to a My Genomes catalog folder, verify it is readable before mutating.
	var catalogEntry *MyGenomesEntry
	if pair, ok := inv.personFolders[personID]; ok && pair[0] != "" {
		ov := inv.catalogByFolder[PathKey(pair[0])]
		if err := requireWritableCatalog(inv, pair[0], ov, "updating this person"); err != nil {
			return nil, err
		}
		if ov != nil {
			catalogEntry = ov
		}
	}
	if catalogEntry != nil {
		catalogEntry.Name = name
		if req.HasNote {
			catalogEntry.Note = note
		}
		if req.HasRelationship {
			catalogEntry.Relationship = rel
		}
		if req.HasFirstTested {
			catalogEntry.FirstTested = ft
		}
		if werr := inv.saveCatalog(ctx, catalogEntry); werr != nil {
			return nil, werr
		}
		// Drop redundant registry overrides now held in genome-config.toml.
		if _, hasReg := inv.reg.People[personID]; hasReg {
			if inv.normMG != "" && isPathWithinRoot(catalogEntry.Folder, inv.normMG) {
				edit := inv.reg.People[personID]
				if len(edit.Primary) > 0 {
					inv.reg.People[personID] = RegistryPerson{Primary: edit.Primary}
				} else {
					delete(inv.reg.People, personID)
				}
			} else {
				edit := inv.reg.People[personID]
				edit.Name = name
				if req.HasNote {
					edit.Note = note
				}
				if req.HasRelationship {
					edit.Relationship = rel
				}
				if req.HasFirstTested {
					edit.FirstTested = ""
				}
				inv.reg.People[personID] = edit
			}
		}
		newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, false)
		if verr != nil {
			return nil, verr
		}
		return &LibraryRevision{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == ""}, nil
	}

	if strings.TrimSpace(inv.opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}
	if _, exists := inv.reg.People[personID]; !exists && len(inv.reg.People) >= MaxRegistryRecords {
		return nil, errEditLimit()
	}
	edit := inv.reg.People[personID]
	edit.Name = name
	if req.HasNote {
		edit.Note = note
	}
	if req.HasRelationship {
		edit.Relationship = rel
	}
	if req.HasFirstTested {
		edit.FirstTested = ft
	}
	inv.reg.People[personID] = edit

	newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, true)
	if verr != nil {
		return nil, verr
	}
	return &LibraryRevision{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == ""}, nil
}

// RemovePerson implements POST /v1/library/people/{id}/remove (and DELETE /v1/library/people/{id}).
func (s *Service) RemovePerson(ctx context.Context, personID string, req RemovePersonRequest) (*LibraryPersonRemoved, error) {
	if !personIDRe.MatchString(personID) {
		return nil, errNotFound("This person is no longer available.")
	}
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and edit fields.")
	}
	if !req.Confirmed {
		return nil, errUsage("Confirm this library change first.")
	}
	if req.DeleteOutputs {
		if err := validateFileIDs(req.DeleteFileIDs); err != nil {
			return nil, err
		}
	} else if len(req.DeleteFileIDs) > 0 {
		return nil, errUsage("delete_file_ids requires delete_outputs to be true.")
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if req.DeleteOutputs && !s.AllowDestructive() {
		return nil, errDestructiveDisabled()
	}
	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}

	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if req.DeleteOutputs && !inv.opts.AllowDestructive {
		return nil, errDestructiveDisabled()
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}

	var person *LibraryPerson
	var sidecarStamps map[string][]sidecarStamp
	if req.DeleteOutputs {
		var release func()
		inv, release, err = s.lockRemoval(ctx, inv, req.DeleteFileIDs, personID, true)
		if err != nil {
			return nil, err
		}
		defer release()
		if blocker := destructiveRemovalBlocker(inv.lib.Truncated, inv.provenanceIncomplete, inv.provenanceOnlineOnly); blocker != nil {
			return nil, blocker
		}
		person = findPerson(inv.lib, personID)
		if person == nil {
			if req.Version == inv.lib.Version {
				return nil, errNotFound("This person is no longer available.")
			}
			return nil, errLibraryChanged("")
		}
		_, sidecarStamps = removableOutputsPlan(person.Files, inv.locations, inv.stamps, inv.normRoots, inv.reg.Origins, inv.prot)
		expectedVersion := computeRemovableOutputsVersion(inv.lib.Version, personID, sidecarStamps)
		if req.Version != expectedVersion {
			return nil, errLibraryChanged("")
		}
	} else {
		if req.Version != inv.lib.Version {
			return nil, errLibraryChanged("")
		}
		person = findPerson(inv.lib, personID)
		if person == nil {
			return nil, errNotFound("This person is no longer available.")
		}
	}

	// Pre-validate catalog readability and persistence backing BEFORE deleting outputs or mutating state.
	var personCatalog *MyGenomesEntry
	if pair, ok := inv.personFolders[personID]; ok && pair[0] != "" {
		ov := inv.catalogByFolder[PathKey(pair[0])]
		if err := requireWritableCatalog(inv, pair[0], ov, "removing this person"); err != nil {
			return nil, err
		}
		if ov != nil {
			personCatalog = ov
		} else if inv.normMG != "" && isGenomeWorkspaceFolder(pair[0], false, inv.normMG) {
			personCatalog = &MyGenomesEntry{
				Folder:           pair[0],
				Name:             person.Name,
				Kind:             "genome",
				PrimaryBySlot:    map[string]string{},
				PrimaryByPathKey: map[string]string{},
				OriginByPathKey:  map[string]Origin{},
				ExcludedPathKeys: map[string]struct{}{},
			}
		}
	}
	if personCatalog == nil && strings.TrimSpace(inv.opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}

	if _, exists := inv.reg.People[personID]; personCatalog == nil && !exists && len(inv.reg.People) >= MaxRegistryRecords {
		return nil, errEditLimit()
	}

	requestCtx := ctx
	var deleted []string
	if req.DeleteOutputs {
		personFileMap := make(map[string]LibraryFile, len(person.Files))
		for _, f := range person.Files {
			personFileMap[f.ID] = f
		}
		if err := inv.preflightRemoval(personID, personCatalog); err != nil {
			return nil, err
		}
		deleted, err = deleteVerifiedOutputsLocked(
			s.cancellableUnlink(ctx, inv),
			inv.checkCatalogAliases,
			req.DeleteFileIDs,
			personFileMap,
			inv.locations,
			inv.stamps,
			inv.normRoots,
			inv.reg.Origins,
			inv.prot,
			inv.opts.AllowDestructive,
			true,
			sidecarStamps,
			nil,
		)
		if len(deleted) == 0 {
			return nil, err
		}
		var cancel context.CancelFunc
		ctx, cancel = removalCleanupContext(ctx)
		defer cancel()
		if err := errors.Join(err, inv.reconcileDeletedOutputs(ctx, deleted)); err != nil {
			// Do not remove the person after a partial deletion.
			return &LibraryPersonRemoved{Version: inv.lib.Version, RefreshRequired: true, Deleted: deleted}, errors.Join(err, s.persistOutputDeletion(ctx, inv))
		}
	}

	// Update My Genomes catalog entry if present.
	catalogHandled := false
	if personCatalog != nil {
		personCatalog.Removed = true
		personCatalog.PrimaryBySlot = map[string]string{}
		for _, slot := range readSlotNames {
			delete(personCatalog.Raw, slot)
		}
		personCatalog.PrimaryByPathKey = map[string]string{}
		if werr := inv.saveCatalog(ctx, personCatalog); werr != nil {
			if len(deleted) != 0 {
				return &LibraryPersonRemoved{Version: inv.lib.Version, RefreshRequired: true, Deleted: deleted}, errors.Join(werr, s.persistOutputDeletion(ctx, inv))
			}
			return nil, werr
		}
		catalogHandled = true
		delete(inv.reg.People, personID)
		for fid, assign := range inv.reg.Assignments {
			if assign.Person == personID {
				delete(inv.reg.Assignments, fid)
			}
		}
	}
	if !catalogHandled {
		edit := inv.reg.People[personID]
		edit.Removed = true
		inv.reg.People[personID] = edit
	}

	newVersion, verr := s.commitAndRefreshLocked(ctx, requestCtx, inv, !catalogHandled)
	if verr != nil && len(deleted) == 0 {
		return nil, verr
	}
	res := &LibraryPersonRemoved{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == ""}
	if req.DeleteOutputs {
		res.Deleted = deleted
	}
	return res, verr
}

// SetPrimary implements POST /v1/library/people/{id}/primary.
func (s *Service) SetPrimary(ctx context.Context, personID string, req SetPrimaryRequest) (*LibraryRevision, error) {
	if !personIDRe.MatchString(personID) {
		return nil, errNotFound("This person is no longer available.")
	}
	if !validLibraryVersion(req.Version) || !fileIDRe.MatchString(req.FileID) {
		return nil, errUsage("Expected a library version and file ID.")
	}
	if req.MateFileID != "" && !fileIDRe.MatchString(req.MateFileID) {
		return nil, errUsage("Expected a library file ID for mate_file_id.")
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}
	person := findPerson(inv.lib, personID)
	if person == nil {
		return nil, errNotFound("This person is no longer available.")
	}
	var targetFile *LibraryFile
	for i := range person.Files {
		if person.Files[i].ID == req.FileID {
			targetFile = &person.Files[i]
			break
		}
	}
	if targetFile == nil {
		return nil, errNotFound("This file is no longer available.")
	}
	targetPath := inv.locations[req.FileID]
	slot := primarySlotForFile(targetFile.Kind, targetPath)
	if slot == "" {
		return nil, errUsage(fmt.Sprintf("%s cannot be set as a default alignment, VCF, or FASTQ.", targetFile.Name))
	}

	mateFileID := req.MateFileID
	var matePath, mateSlot string
	var selectedReads map[string]string
	if isReadSlot(slot) {
		observations := inv.readObservations()
		target := observedRead(targetPath, OriginLab, observations)
		choice := &readChoice{R1: target, Origin: "explicit_default"}
		if slot == "fastq_r2" {
			choice.R1 = nil
			choice.R2 = target
		}
		if mateFileID != "" {
			var mateFile *LibraryFile
			for i := range person.Files {
				if person.Files[i].ID == mateFileID {
					mateFile = &person.Files[i]
					break
				}
			}
			if mateFile == nil {
				return nil, errNotFound("This mate is no longer available.")
			}
			if mateFile.Kind != KindFASTQ {
				return nil, errUsage("Choose two FASTQ files for a read pair.")
			}
			mate := observedRead(inv.locations[mateFileID], OriginLab, observations)
			if slot == "fastq_r2" {
				choice.R1 = mate
			} else {
				choice.R2 = mate
			}
		}
		var inventory []*readCandidate
		for _, f := range person.Files {
			if f.Kind == KindFASTQ {
				inventory = append(inventory, observedRead(inv.locations[f.ID], f.Origin, observations))
			}
		}
		result := resolveReadSet(readRequest{Candidates: inventory, Explicit: choice})
		if result.Status != "complete_pair" && result.Status != "single_end" {
			return nil, errUsage("Read defaults are " + strings.ReplaceAll(result.Status, "_", " ") + "; choose a complete pair of distinct files.")
		}
		selectedReads = readChoicePaths(result.Selected)
		mateSlot = fastqMateSlot(slot)
		matePath = selectedReads[mateSlot]
		mateFileID = ""
		if matePath != "" {
			for _, f := range person.Files {
				if inv.locations[f.ID] == matePath {
					mateFileID = f.ID
					break
				}
			}
		}
		if matePath == "" {
			mateSlot = ""
		}
	} else if mateFileID != "" {
		return nil, errUsage("Only FASTQ defaults take a mate file.")
	}
	clearFastqR2 := isReadSlot(slot) && mateFileID == "" && slot == "fastq_r1"

	// Pre-validate catalog readability before mutating any maps.
	var catalogEntry *MyGenomesEntry
	if pair, ok := inv.personFolders[personID]; ok && pair[0] != "" {
		ov := inv.catalogByFolder[PathKey(pair[0])]
		if err := requireWritableCatalog(inv, pair[0], ov, "setting default files"); err != nil {
			return nil, err
		}
		catalogEntry = ov
	}
	if catalogEntry == nil && strings.TrimSpace(inv.opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}

	// Sync to My Genomes catalog if present.
	syncedCatalog := false
	if catalogEntry != nil {
		if catalogEntry.PrimaryBySlot == nil {
			catalogEntry.PrimaryBySlot = map[string]string{}
		}
		if selectedReads != nil {
			applyEntryReadPaths(catalogEntry, selectedReads)
		} else {
			catalogEntry.PrimaryBySlot[slot] = targetPath
			catalogEntry.PrimaryByPathKey = map[string]string{}
			for sl, p := range catalogEntry.PrimaryBySlot {
				catalogEntry.PrimaryByPathKey[PathKey(p)] = sl
			}
		}
		if werr := inv.saveCatalog(ctx, catalogEntry); werr != nil {
			return nil, werr
		}
		syncedCatalog = true
	}

	registryChanged := !syncedCatalog
	if syncedCatalog {
		if edit, exists := inv.reg.People[personID]; exists {
			if isReadSlot(slot) {
				for _, readSlot := range readSlotNames {
					if _, exists := edit.Primary[readSlot]; exists {
						delete(edit.Primary, readSlot)
						registryChanged = true
					}
				}
			} else if _, exists := edit.Primary[slot]; exists {
				delete(edit.Primary, slot)
				registryChanged = true
			}
			if isEmptyPersonEdit(edit) {
				delete(inv.reg.People, personID)
			} else {
				inv.reg.People[personID] = edit
			}
		}
	} else {
		if _, exists := inv.reg.People[personID]; !exists && len(inv.reg.People) >= MaxRegistryRecords {
			return nil, errEditLimit()
		}
		edit := inv.reg.People[personID]
		if edit.Primary == nil {
			edit.Primary = map[string]string{}
		}
		edit.Primary[slot] = req.FileID
		if mateFileID != "" && mateSlot != "" {
			edit.Primary[mateSlot] = mateFileID
		} else if clearFastqR2 {
			edit.Primary["fastq_r2"] = ""
		}
		inv.reg.People[personID] = edit
	}

	if isReadSlot(slot) && clearPendingReadRestores(inv.reg, personID) {
		registryChanged = true
	}
	newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, registryChanged)
	if verr != nil {
		return nil, verr
	}
	return &LibraryRevision{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == ""}, nil
}

func isEmptyPersonEdit(e RegistryPerson) bool {
	return e.Name == "" && e.Note == "" && e.Relationship == "" && !e.Created && e.FirstTested == "" && len(e.Primary) == 0 && !e.Removed
}

// SetVisibility implements POST /v1/library/files/{id}/visibility.
func (s *Service) SetVisibility(ctx context.Context, fileID, version string, confirmed, listed bool) (*LibraryRevision, error) {
	return s.SetVisibilityBatch(ctx, SetVisibilityBatchRequest{
		Version:   version,
		Confirmed: confirmed,
		Listed:    listed,
		FileIDs:   []string{fileID},
	})
}

// SetVisibilityBatch implements POST /v1/library/files/visibility.
func (s *Service) SetVisibilityBatch(ctx context.Context, req SetVisibilityBatchRequest) (*LibraryRevision, error) {
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and edit fields.")
	}
	if !req.Confirmed {
		return nil, errUsage("Confirm this library change first.")
	}
	if err := validateFileIDs(req.FileIDs); err != nil {
		return nil, err
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}

	needsRegistry := false
	if !req.Listed {
		// Unlisting: every file_id must currently be listed (person or unassigned).
		validOwners := make(map[string]string)
		for _, f := range inv.lib.Unassigned {
			validOwners[f.ID] = ""
		}
		for _, p := range inv.lib.People {
			for _, f := range p.Files {
				validOwners[f.ID] = p.ID
			}
		}
		for _, fid := range req.FileIDs {
			if _, ok := validOwners[fid]; !ok {
				return nil, errNotFound("This file is no longer available.")
			}
		}

		// Pre-validate all affected catalogs (and registry persistence requirement) BEFORE mutating anything.
		projected := len(inv.reg.Visibility)
		catalogAuthoritative := make(map[string]bool)
		for _, fid := range req.FileIDs {
			loc := inv.locations[fid]
			pk := PathKey(loc)
			if err := checkEnclosingUnreadableCatalogs(inv, loc, "unlisting files"); err != nil {
				return nil, err
			}
			for _, ov := range inv.allOverlays {
				if ov == nil {
					continue
				}
				inFiles := false
				for i := range ov.Files {
					if PathKey(ov.Files[i].Path) == pk {
						inFiles = true
						break
					}
				}
				inside := isPathWithinRoot(loc, ov.Folder) && loc != ov.Folder
				if !inFiles && !inside {
					continue
				}
				if err := requireWritableCatalog(inv, ov.Folder, ov, "unlisting files"); err != nil {
					return nil, err
				}
				if !ov.Removed {
					catalogAuthoritative[fid] = true
				}
			}
			// A registry-assigned file overrides folder-detected ownership in the scanner and skips
			// catalog exclusion checks, so we must keep an authoritative hidden registry record.
			if _, hasRegAssign := inv.reg.Assignments[fid]; hasRegAssign {
				catalogAuthoritative[fid] = false
			}
			_, exists := inv.reg.Visibility[fid]
			if !catalogAuthoritative[fid] {
				needsRegistry = true
				if !exists {
					projected++
				}
			} else if exists {
				projected--
			}
		}
		if projected > MaxRegistryRecords {
			return nil, errEditLimit()
		}
		if needsRegistry && strings.TrimSpace(inv.opts.RegistryPath) == "" {
			return nil, errLibraryReadOnly("Library edits require a configured library state path.")
		}

		// Sync with My Genomes catalogs that own or enclose these files.
		touchedEntries := make(map[string]*MyGenomesEntry)
		for _, fid := range req.FileIDs {
			loc := inv.locations[fid]
			pk := PathKey(loc)
			for _, ov := range inv.allOverlays {
				if ov == nil {
					continue
				}
				inFiles := false
				for i := range ov.Files {
					if PathKey(ov.Files[i].Path) == pk {
						inFiles = true
						ov.Files[i].Hidden = true
						touchedEntries[ov.Folder] = ov
					}
				}
				inside := isPathWithinRoot(loc, ov.Folder) && loc != ov.Folder
				if inFiles || inside {
					if inside {
						if rel, rerr := filepath.Rel(ov.Folder, loc); rerr == nil {
							relSlash := filepath.ToSlash(rel)
							found := false
							for _, ex := range ov.Excluded {
								if ex == relSlash {
									found = true
									break
								}
							}
							if !found {
								ov.Excluded = append(ov.Excluded, relSlash)
								if ov.ExcludedPathKeys == nil {
									ov.ExcludedPathKeys = map[string]struct{}{}
								}
								ov.ExcludedPathKeys[pk] = struct{}{}
							}
							touchedEntries[ov.Folder] = ov
						}
					}
					for slot, target := range ov.PrimaryBySlot {
						if PathKey(target) == pk {
							delete(ov.PrimaryBySlot, slot)
							delete(ov.Raw, slot)
							delete(ov.PrimaryByPathKey, pk)
							touchedEntries[ov.Folder] = ov
						}
					}
				}
			}
		}
		for _, ov := range touchedEntries {
			if werr := inv.saveCatalog(ctx, ov); werr != nil {
				return nil, werr
			}
		}

		for _, fid := range req.FileIDs {
			pid := validOwners[fid]
			previous := inv.reg.Visibility[fid]
			if previous.Primary != nil && previous.Primary.PersonID != pid {
				previous.Primary = nil
			}
			if catalogAuthoritative[fid] && previous.Primary == nil {
				delete(inv.reg.Visibility, fid)
				continue
			}
			visEntry := RegistryVisEntry{Location: inv.locations[fid], Hidden: true, Primary: previous.Primary}
			if previous.Primary != nil {
				needsRegistry = true
			}
			if pid != "" {
				if edit, ok := inv.reg.People[pid]; ok && len(edit.Primary) > 0 {
					var heldSlots []string
					heldMate := map[string]string{}
					for slot, target := range edit.Primary {
						if target == fid {
							heldSlots = append(heldSlots, slot)
							if ms := fastqMateSlot(slot); ms != "" && edit.Primary[ms] != "" {
								heldMate[ms] = edit.Primary[ms]
							}
						}
					}
					if len(heldSlots) > 0 && visEntry.Primary == nil {
						visEntry.Primary = &RemovedPrimaryRecord{
							PersonID: pid,
							Slots:    heldSlots,
							Mate:     heldMate,
						}
					}
				}
			}
			inv.reg.Visibility[fid] = visEntry
		}
		// Capture both defaults before dropping R1, which clears the pair.
		for _, fid := range req.FileIDs {
			dropFileFromAllRegistryPrimaries(fid, inv.reg)
		}
	} else {
		// Restoring: every file_id must currently be unlisted.
		unlistedSet := make(map[string]struct{}, len(inv.lib.Unlisted))
		for _, f := range inv.lib.Unlisted {
			unlistedSet[f.ID] = struct{}{}
		}
		for _, fid := range req.FileIDs {
			if _, ok := unlistedSet[fid]; !ok {
				return nil, errNotFound("This file is no longer available.")
			}
		}

		// Pre-validate all affected catalogs before mutating anything.
		for _, fid := range req.FileIDs {
			loc := inv.locations[fid]
			pk := PathKey(loc)
			if err := checkEnclosingUnreadableCatalogs(inv, loc, "restoring files"); err != nil {
				return nil, err
			}
			for _, ov := range inv.allOverlays {
				if ov == nil {
					continue
				}
				affected := false
				for i := range ov.Files {
					if PathKey(ov.Files[i].Path) == pk && ov.Files[i].Hidden {
						affected = true
						break
					}
				}
				if !affected && isPathWithinRoot(loc, ov.Folder) && loc != ov.Folder {
					if _, excl := ov.ExcludedPathKeys[pk]; excl {
						affected = true
					}
				}
				if affected {
					if err := requireWritableCatalog(inv, ov.Folder, ov, "restoring files"); err != nil {
						return nil, err
					}
				}
			}
			if _, hasVis := inv.reg.Visibility[fid]; hasVis {
				needsRegistry = true
			}
		}
		if needsRegistry && strings.TrimSpace(inv.opts.RegistryPath) == "" {
			return nil, errLibraryReadOnly("Library edits require a configured library state path.")
		}

		touchedEntries := make(map[string]*MyGenomesEntry)
		for _, fid := range req.FileIDs {
			loc := inv.locations[fid]
			pk := PathKey(loc)
			for _, ov := range inv.allOverlays {
				if ov == nil {
					continue
				}
				for i := range ov.Files {
					if PathKey(ov.Files[i].Path) == pk && ov.Files[i].Hidden {
						ov.Files[i].Hidden = false
						touchedEntries[ov.Folder] = ov
					}
				}
				if isPathWithinRoot(loc, ov.Folder) && loc != ov.Folder {
					if rel, rerr := filepath.Rel(ov.Folder, loc); rerr == nil {
						relSlash := filepath.ToSlash(rel)
						filtered := make([]string, 0, len(ov.Excluded))
						removed := false
						for _, ex := range ov.Excluded {
							if ex == relSlash {
								removed = true
								continue
							}
							filtered = append(filtered, ex)
						}
						if removed {
							ov.Excluded = filtered
							delete(ov.ExcludedPathKeys, pk)
							touchedEntries[ov.Folder] = ov
						}
					}
				}
			}
		}
		for _, ov := range touchedEntries {
			if werr := inv.saveCatalog(ctx, ov); werr != nil {
				return nil, werr
			}
		}

		for _, fid := range req.FileIDs {
			saved, exists := inv.reg.Visibility[fid]
			if !exists {
				continue
			}
			pending := false
			if held := saved.Primary; held != nil && held.PersonID != "" {
				edit := inv.reg.People[held.PersonID]
				if edit.Primary == nil {
					edit.Primary = map[string]string{}
				}
				catalog := map[string]string{}
				var catalogSlots map[string]string
				if pair, exists := inv.personFolders[held.PersonID]; exists {
					entry := inv.catalogByFolder[PathKey(pair[0])]
					catalog = entryReadPaths(entry)
					if entry != nil {
						catalogSlots = entry.PrimaryBySlot
					}
				}
				paths := map[string]string{}
				if person := findPerson(inv.lib, held.PersonID); person != nil {
					for _, f := range person.Files {
						paths[f.ID] = inv.locations[f.ID]
					}
				}
				for _, restoredID := range req.FileIDs {
					assignment, assigned := inv.reg.Assignments[restoredID]
					if !assigned || assignment.Person == held.PersonID {
						paths[restoredID] = inv.locations[restoredID]
					}
				}
				for _, p := range catalog {
					if p != "" {
						paths[PathID(p)] = p
					}
				}
				edit.Primary, pending = restoreRegistryReadDefaults(catalog, edit.Primary, held, fid, paths)
				for _, slot := range held.Slots {
					if !isReadSlot(slot) && edit.Primary[slot] == "" && catalogSlots[slot] == "" {
						edit.Primary[slot] = fid
					}
				}
				inv.reg.People[held.PersonID] = edit
			}
			if _, visOnly := inv.visOnlyIDs[fid]; visOnly || pending {
				saved.Hidden = false
				if !pending {
					saved.Primary = nil
				}
				saved.MyGenomes = nil
				inv.reg.Visibility[fid] = saved
			} else {
				delete(inv.reg.Visibility, fid)
			}
		}
		inv.retryPendingReadRestores(req.FileIDs)

	}

	newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, needsRegistry)
	if verr != nil {
		return nil, verr
	}
	return &LibraryRevision{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == ""}, nil
}

// SetFileOrigin implements POST /v1/library/files/{id}/origin.
func (s *Service) SetFileOrigin(ctx context.Context, fileID, version string, origin Origin) (*LibraryRevision, error) {
	return s.SetFileOrigins(ctx, SetFileOriginsRequest{
		Version: version,
		Origin:  origin,
		FileIDs: []string{fileID},
	})
}

// SetFileOrigins implements POST /v1/library/files/origin.
func (s *Service) SetFileOrigins(ctx context.Context, req SetFileOriginsRequest) (*LibraryRevision, error) {
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and origin.")
	}
	if req.Origin != OriginLab && req.Origin != OriginGenerated {
		return nil, errUsage("Choose lab or generated for file origin.")
	}
	if err := validateFileIDs(req.FileIDs); err != nil {
		return nil, err
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}

	knownFiles := make(map[string]LibraryFile)
	for _, f := range inv.lib.Unassigned {
		knownFiles[f.ID] = f
	}
	for _, p := range inv.lib.People {
		for _, f := range p.Files {
			knownFiles[f.ID] = f
		}
	}
	for _, fid := range req.FileIDs {
		if _, ok := knownFiles[fid]; !ok {
			return nil, errNotFound("This file is no longer available.")
		}
	}

	// Pre-validate every affected catalog BEFORE mutating or writing any file.
	projected := len(inv.reg.Origins)
	affectedByFID := make(map[string][]*MyGenomesEntry, len(req.FileIDs))
	needsRegistry := false
	for _, fid := range req.FileIDs {
		loc := inv.locations[fid]
		pk := PathKey(loc)
		if err := checkEnclosingUnreadableCatalogs(inv, loc, "updating file origin"); err != nil {
			return nil, err
		}
		for _, ov := range inv.allOverlays {
			if ov == nil {
				continue
			}
			_, inOrigins := ov.OriginByPathKey[pk]
			_, inExcluded := ov.ExcludedPathKeys[pk]
			inside := isPathWithinRoot(loc, ov.Folder) && loc != ov.Folder && !inExcluded
			if !inOrigins && !inside {
				continue
			}
			if err := requireWritableCatalog(inv, ov.Folder, ov, "updating file origin"); err != nil {
				return nil, err
			}
			if !isAuthorizedCatalogDir(ov.Folder, inv.normRoots, inv.normMG) {
				return nil, errPathNotAllowed(fmt.Sprintf("Cannot change file origin because source catalog %s is outside allowed writable folders.", ov.Folder))
			}
			affectedByFID[fid] = append(affectedByFID[fid], ov)
		}
		_, exists := inv.reg.Origins[fid]
		if len(affectedByFID[fid]) == 0 {
			needsRegistry = true
			if !exists {
				projected++
			}
		} else if exists {
			projected--
		}
	}
	if projected > MaxRegistryRecords {
		return nil, errEditLimit()
	}
	if needsRegistry && strings.TrimSpace(inv.opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}

	// Update validated My Genomes catalogs recording or enclosing each file.
	touchedEntries := make(map[string]*MyGenomesEntry)
	for _, fid := range req.FileIDs {
		loc := inv.locations[fid]
		pk := PathKey(loc)
		lf := knownFiles[fid]
		for _, ov := range affectedByFID[fid] {
			updated := false
			for i := range ov.Files {
				if PathKey(ov.Files[i].Path) == pk {
					ov.Files[i].Origin = req.Origin
					updated = true
				}
			}
			if !updated {
				ov.Files = append(ov.Files, CatalogFileRecord{
					Path:   loc,
					Role:   kindToCatalogRole(lf.Kind),
					Origin: req.Origin,
				})
			}
			if ov.OriginByPathKey == nil {
				ov.OriginByPathKey = map[string]Origin{}
			}
			ov.OriginByPathKey[pk] = req.Origin
			touchedEntries[ov.Folder] = ov
		}
	}
	for _, ov := range touchedEntries {
		if werr := inv.saveCatalog(ctx, ov); werr != nil {
			return nil, werr
		}
	}

	for fid := range affectedByFID {
		delete(inv.reg.Origins, fid)
	}
	for _, fid := range req.FileIDs {
		if len(affectedByFID[fid]) == 0 {
			inv.reg.Origins[fid] = req.Origin
		}
	}

	newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, needsRegistry)
	if verr != nil {
		return nil, verr
	}
	return &LibraryRevision{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == ""}, nil
}

// MoveFilePerson implements POST /v1/library/files/{id}/person.
func (s *Service) MoveFilePerson(ctx context.Context, fileID string, req MoveFilePersonRequest) (_ *LibraryFileMoved, err error) {
	defer preserveOwnershipCancellation(ctx, &err)
	if !fileIDRe.MatchString(fileID) {
		return nil, errNotFound("That file or destination person was not found.")
	}
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and destination.")
	}
	targetPID := strings.TrimSpace(req.PersonID)
	newName := strings.TrimSpace(req.Name)
	if (targetPID == "") == (newName == "") {
		return nil, errUsage("Provide either an existing person_id or a new person name.")
	}
	if newName != "" && (len(req.Name) > 120 || !isPrintableSingleLine(req.Name)) {
		return nil, errUsage("Enter a name of at most 120 printable characters.")
	}
	if targetPID != "" && !personIDRe.MatchString(targetPID) {
		return nil, errNotFound("That file or destination person was not found.")
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}

	// Find the file and its current owner.
	var fileObj *LibraryFile
	currentOwnerID := ""
	for i := range inv.lib.People {
		for j := range inv.lib.People[i].Files {
			if inv.lib.People[i].Files[j].ID == fileID {
				cp := inv.lib.People[i].Files[j]
				fileObj = &cp
				currentOwnerID = inv.lib.People[i].ID
				break
			}
		}
		if fileObj != nil {
			break
		}
	}
	if fileObj == nil {
		for i := range inv.lib.Unassigned {
			if inv.lib.Unassigned[i].ID == fileID {
				cp := inv.lib.Unassigned[i]
				fileObj = &cp
				break
			}
		}
	}
	if fileObj == nil {
		return nil, errNotFound("That file or destination person was not found.")
	}
	loc := inv.locations[fileID]
	if err := s.completeOwnership(ctx, inv, loc, targetPID); err != nil {
		return nil, err
	}

	destPersonID := targetPID
	destName := newName
	if destPersonID != "" {
		destP := inv.ownershipPerson(destPersonID)
		if destP == nil {
			return nil, errNotFound("That file or destination person was not found.")
		}
		destName = destP.Name
		if destPersonID == currentOwnerID && !inv.hasOtherClaim(loc, destPersonID) {
			return &LibraryFileMoved{Version: inv.lib.Version, PersonID: destPersonID}, nil
		}
	}

	if inv.lib.Truncated {
		meta, err := statLocalPathNoFollow(loc)
		if err != nil || !meta.IsRegular || meta.IsSymlink || stampFromMeta(meta) != inv.stamps[fileID] {
			return nil, errFileChanged()
		}
		fileObj.Origin = EffectiveOriginWithIdentity(fileID, loc, fileIdentityFromStamp(inv.stamps[fileID]), inv.reg.Origins, inv.allOverlays, inv.prot)
	}

	// If MyGenomesRoot is configured, persist move directly in genome-config.toml.
	if inv.normMG != "" {
		var destEntry *MyGenomesEntry
		if destPersonID != "" {
			if pair, ok := inv.personFolders[destPersonID]; ok && pair[0] != "" {
				ov := inv.catalogByFolder[PathKey(pair[0])]
				if err := requireWritableCatalog(inv, pair[0], ov, "moving files"); err != nil {
					return nil, err
				}
				destEntry = ov
			}
		}
		var sources []*MyGenomesEntry
		if destEntry != nil || destPersonID == "" {
			sources, err = inv.ownershipSources(loc, destEntry, "moving files")
			if err != nil {
				return nil, err
			}
		}
		if destEntry == nil && destPersonID == "" {
			kind := "genome"
			if fileObj.Kind == KindRAW {
				kind = "microarray"
			}
			var cerr error
			destEntry, cerr = inv.createCatalog(ctx, destName, kind, "", "")
			if cerr != nil {
				return nil, cerr
			}
			destPersonID = PathID(destEntry.Folder)
		}
		if destEntry != nil {
			origin := fileObj.Origin
			if origin != OriginGenerated {
				origin = OriginLab
			}
			st := inv.stamps[fileID]
			sz := st.Size
			mt := st.MtimeNs / 1e9
			rec := CatalogFileRecord{
				Path:   loc,
				Role:   kindToCatalogRole(fileObj.Kind),
				Origin: origin,
				Size:   &sz,
				Mtime:  &mt,
				Added:  time.Now().UTC().Format("2006-01-02T15:04:05Z"),
				User:   true,
			}
			if err := inv.transferOwnership(ctx, destEntry, sources, rec); err != nil {
				return nil, err
			}
			dropFileFromAllRegistryPrimaries(fileID, inv.reg)
			newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, false)
			if verr != nil {
				return nil, verr
			}
			return &LibraryFileMoved{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == "", PersonID: destPersonID}, nil
		}
	}

	// Registry-only assignment move.
	if strings.TrimSpace(inv.opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}
	if destPersonID == "" {
		if len(inv.reg.People) >= MaxRegistryRecords {
			return nil, errEditLimit()
		}
		destPersonID = newHexToken16()
		inv.reg.People[destPersonID] = RegistryPerson{
			Name:    destName,
			Created: true,
		}
	}
	// Compute browse fingerprint through confined parent dir.
	rootPath, relSlash, _, ok := matchPathInRoots(inv.scanRoots, loc)
	if !ok {
		return nil, errPathNotAllowed("This file is outside allowed folders.")
	}
	parentFD, ownsParent, base, err := openRelParentNoFollow(rootPath, relSlash)
	if err != nil {
		return nil, errPathNotAllowed("Refusing to access file through a symbolic link.")
	}
	fp, _, ferr := ComputeBrowseFingerprint(parentFD, base)
	if ownsParent {
		_ = parentFD.Close()
	}
	if ferr != nil {
		if errors.Is(ferr, confined.ErrOnlineOnly) {
			return nil, errFileOnlineOnly(base)
		}
		return nil, errFileChanged()
	}
	if _, exists := inv.reg.Assignments[fileID]; !exists && len(inv.reg.Assignments) >= MaxRegistryRecords {
		return nil, errEditLimit()
	}
	inv.reg.Assignments[fileID] = RegistryAssignment{
		Person:      destPersonID,
		Name:        destName,
		Fingerprint: fp,
		Location:    loc,
	}
	dropFileFromAllRegistryPrimaries(fileID, inv.reg)
	newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, true)
	if verr != nil {
		return nil, verr
	}
	return &LibraryFileMoved{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == "", PersonID: destPersonID}, nil
}

// Register implements POST /v1/library/register.
func (s *Service) Register(ctx context.Context, req RegisterRequest) (_ *LibraryRegistration, err error) {
	defer preserveOwnershipCancellation(ctx, &err)
	if !validLibraryVersion(req.Version) || !validLibraryVersion(req.FileVersion) ||
		req.Root == "" || len(req.Root) > 4096 || req.Path == "" || len(req.Path) > 4096 {
		return nil, errUsage("Invalid genome selection.")
	}
	if (req.PersonID == "") == (req.Name == "") {
		return nil, errUsage("Invalid genome selection.")
	}
	if len(req.PersonID) > 4096 || len(req.Name) > 4096 {
		return nil, errUsage("Invalid genome selection.")
	}
	cleanName := strings.TrimSpace(req.Name)
	if req.PersonID == "" {
		if cleanName == "" || len(req.Name) > 120 || !isPrintableSingleLine(cleanName) {
			return nil, errUsage("Choose a person or enter a name of at most 120 characters.")
		}
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}

	opts, _ := s.snapshotConfigWithGen()
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	normRoots := normalizeConfiguredRoots(effectiveBrowseRoots(opts))

	selection, err := s.resolveGenomeSelectionWith(ctx, normRoots, req.Root, req.Path, opts.IsOnlineOnlyPath != nil, isOnlineOnly)
	if err != nil {
		return nil, err
	}
	if selection.FileVersion != req.FileVersion {
		return nil, errFileChanged()
	}
	selectedID := PathID(selection.Path)

	// Canonical request hash for idempotent registration replay.
	reqMap := map[string]any{
		"version":      req.Version,
		"file_version": req.FileVersion,
		"root":         req.Root,
		"path":         req.Path,
	}
	if req.PersonID != "" {
		reqMap["person_id"] = req.PersonID
	} else {
		reqMap["name"] = req.Name
	}
	reqDigestBytes := sha256.Sum256(encodePythonCanonicalJSON(reqMap))
	requestID := hex.EncodeToString(reqDigestBytes[:])

	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	// A Windows browse root can spell the My Genomes folder differently.
	// Keep the scanned spelling for the catalog and receipt, or the external
	// catalog pass will list the same file under a second, case-sensitive ID.
	fileID, catalogPath := selectedID, selection.Path
	if runtime.GOOS == "windows" && inv.normMG != "" && inv.locations[fileID] == "" {
		key := PathKey(selection.Path)
		for id, path := range inv.locations {
			if PathKey(path) == key && inv.stamps[id] == selection.Stamp {
				fileID, catalogPath = id, path
				break
			}
		}
	}
	if saved := inv.reg.Registration; saved != nil && saved.Request == requestID && (saved.FileID == fileID || saved.FileID == selectedID) {
		return &LibraryRegistration{
			PersonID: saved.PersonID,
			FileID:   saved.FileID,
			Version:  saved.Version,
		}, nil
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}
	// Refuse registering a currently unlisted/hidden file.
	for _, uf := range inv.lib.Unlisted {
		if uf.ID == fileID {
			return nil, errFileUnlisted()
		}
	}
	if inv.reg.Visibility[fileID].Hidden || inv.reg.Visibility[selectedID].Hidden {
		return nil, errFileUnlisted()
	}
	if err := s.completeOwnership(ctx, inv, catalogPath, req.PersonID); err != nil {
		return nil, err
	}

	personID := req.PersonID
	name := cleanName
	if personID != "" {
		existing := inv.ownershipPerson(personID)
		if existing == nil {
			return nil, errNotFound("This person is no longer available.")
		}
		name = existing.Name
	}

	// Re-verify selection under lock so concurrent swaps are caught.
	currentSel, err := s.resolveGenomeSelectionWith(ctx, normRoots, req.Root, req.Path, opts.IsOnlineOnlyPath != nil, isOnlineOnly)
	if err != nil {
		return nil, err
	}
	if currentSel.Fingerprint != selection.Fingerprint || currentSel.FileVersion != selection.FileVersion || currentSel.Path != selection.Path {
		return nil, errFileChanged()
	}
	if inv.normMG != "" {
		var targetEntry *MyGenomesEntry
		if personID != "" {
			if pair, ok := inv.personFolders[personID]; ok && pair[0] != "" {
				ov := inv.catalogByFolder[PathKey(pair[0])]
				if err := requireWritableCatalog(inv, pair[0], ov, "registering files"); err != nil {
					return nil, err
				}
				targetEntry = ov
			}
		}
		sources, err := inv.ownershipSources(catalogPath, targetEntry, "registering files")
		if err != nil {
			return nil, err
		}

		if targetEntry == nil {
			var cerr error
			targetEntry, cerr = inv.createCatalog(ctx, name, "genome", "", "")
			if cerr != nil {
				return nil, cerr
			}
			personID = PathID(targetEntry.Folder)
		}
		origin := EffectiveOriginWithIdentity(fileID, catalogPath, fileIdentityFromStamp(selection.Stamp), inv.reg.Origins, inv.allOverlays, inv.prot)
		sz := selection.Stamp.Size
		mt := selection.Stamp.MtimeNs / 1e9
		rec := CatalogFileRecord{
			Path:   catalogPath,
			Role:   kindToCatalogRole(selection.Kind),
			Origin: origin,
			Size:   &sz,
			Mtime:  &mt,
			Added:  time.Now().UTC().Format("2006-01-02T15:04:05Z"),
			User:   true,
		}
		if inv.verifiedReadStamps == nil {
			inv.verifiedReadStamps = map[string]FileStamp{}
		}
		inv.verifiedReadStamps[fileID] = selection.Stamp
		inv.locations[fileID] = catalogPath
		if err := inv.transferOwnership(ctx, targetEntry, sources, rec); err != nil {
			return nil, err
		}
	} else {
		if strings.TrimSpace(inv.opts.RegistryPath) == "" {
			return nil, errLibraryReadOnly("Library edits require a configured library state path.")
		}
		if personID == "" {
			personID = newHexToken16()
		}
		if _, exists := inv.reg.Assignments[fileID]; !exists && len(inv.reg.Assignments) >= MaxRegistryRecords {
			return nil, errEditLimit()
		}
		inv.reg.Assignments[fileID] = RegistryAssignment{
			Person:      personID,
			Name:        name,
			Fingerprint: selection.Fingerprint,
			Location:    selection.Path,
			Root:        req.Root,
			Path:        req.Path,
		}
	}

	// Write registry with new revision, then compute final version and persist replay receipt.
	version, err := s.commitRegistryAndRescanLocked(ctx, inv, false)
	if err != nil {
		return nil, err
	}
	receipt := &LibraryRegistration{
		PersonID:        personID,
		FileID:          fileID,
		Version:         mutationReceiptVersion(version, inv.lib.Version),
		RefreshRequired: version == "",
	}
	if version != "" && strings.TrimSpace(inv.opts.RegistryPath) != "" {
		inv.reg.Registration = &RegistrationReplay{
			Request:  requestID,
			PersonID: personID,
			FileID:   fileID,
			Version:  version,
		}
		// Keep the revision so the returned version stays valid for the next edit.
		if werr := inv.writeRegistry(ctx); werr != nil {
			_ = s.invalidateCacheDurable()
			receipt.Version, receipt.RefreshRequired = inv.lib.Version, true
			return receipt, nil
		}
		if ierr := s.invalidateCacheDurable(); ierr != nil {
			receipt.Version, receipt.RefreshRequired = inv.lib.Version, true
			return receipt, nil
		}
	}
	return receipt, nil
}

// SetFileFactOverrides writes [override] facts into wgsextract.sample.toml for fileID,
// enforcing optimistic concurrency, confined no-follow atomic 0600 write + file lock,
// and immediate scanner cache invalidation.
func (s *Service) SetFileFactOverrides(ctx context.Context, fileID string, req SetFileFactsRequest) (*LibraryRevision, error) {
	if !fileIDRe.MatchString(fileID) {
		return nil, errNotFound("This file is no longer available.")
	}
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and fact overrides.")
	}
	if req.Sex == nil && req.Platform == nil {
		return nil, errUsage("Provide at least one fact override (sex or platform).")
	}

	overrides := make(map[string]string)
	if req.Sex != nil {
		val := strings.TrimSpace(*req.Sex)
		if val == "" {
			overrides["sex"] = ""
		} else {
			norm, ok := normalizeSexOverride(val)
			if !ok {
				return nil, errUsage("Sex override must be Male, Female, Other, or Unknown.")
			}
			overrides["sex"] = norm
		}
	}
	if req.Platform != nil {
		val := strings.TrimSpace(*req.Platform)
		if val == "" {
			overrides["platform"] = ""
		} else if len(val) > 64 || !isPrintableSingleLine(val) {
			return nil, errUsage("Invalid platform override.")
		} else {
			overrides["platform"] = val
		}
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	if req.Version != inv.lib.Version {
		return nil, errLibraryChanged("")
	}
	if req.Platform != nil && strings.TrimSpace(inv.opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}

	loc, ok := inv.locations[fileID]
	if !ok || loc == "" {
		return nil, errNotFound("This file is no longer available.")
	}
	if _, _, allowed := findAllowedRootForPath(inv.scanRoots, loc); !allowed {
		return nil, errPathNotAllowed("Refusing to write workspace outside allowed folders.")
	}

	// Determine the owning folder (person folder if file is inside it, else file's directory)
	// and classify genome-folder status identically to the SampleWorkspace reader.
	folder := filepath.Dir(loc)
	for _, p := range inv.lib.People {
		for _, f := range p.Files {
			if f.ID == fileID {
				if pair, exists := inv.personFolders[p.ID]; exists && pair[0] != "" && isPathWithinRoot(loc, pair[0]) {
					folder = pair[0]
				}
				break
			}
		}
	}
	_, hasCatalog := inv.catalogByFolder[PathKey(folder)]
	if !hasCatalog {
		_, hasCatalog = inv.unreadableCatalogs[folder]
	}
	isGenomeFolder := isGenomeWorkspaceFolder(folder, hasCatalog, inv.normMG)

	if err := WriteSampleWorkspaceOverrideConfined(ctx, folder, loc, isGenomeFolder, overrides, inv.workspaceStamps[folder], inv.isOnlineOnly); err != nil {
		return nil, err
	}
	// Advance mutation revision (and clear registration replay) so even platform-only edits
	// produce a new library version and preserve optimistic concurrency.
	newVersion, verr := s.commitRegistryAndRescanLocked(ctx, inv, req.Platform != nil)
	if verr != nil {
		return nil, verr
	}
	return &LibraryRevision{Version: mutationReceiptVersion(newVersion, inv.lib.Version), RefreshRequired: newVersion == ""}, nil
}
