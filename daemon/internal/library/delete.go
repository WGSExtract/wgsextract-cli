package library

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// DeleteOutputsRequest is the input for POST /v1/library/outputs/delete.
type DeleteOutputsRequest struct {
	Version    string              `json:"version"`
	Confirmed  bool                `json:"confirmed"`
	FileIDs    []string            `json:"file_ids"`
	PersonID   string              `json:"person_id,omitempty"`
	FileStamps map[string][5]int64 `json:"file_stamps,omitempty"`
}

// DeleteOutputsResult is the response for POST /v1/library/outputs/delete.
type DeleteOutputsResult struct {
	Version         string   `json:"version"`
	Deleted         []string `json:"deleted"`
	RefreshRequired bool     `json:"refresh_required,omitempty"`
}

type sidecarStamp struct {
	Path  string
	Stamp FileStamp
}

// VerifiedFile is a regular, non-symlink file verified inside an allowed root.
type VerifiedFile struct {
	Root  string
	Parts []string
	Path  string
	Stamp FileStamp
}

type formatIndexRule struct {
	dataSuffixes []string
	idxSuffixes  []string
}

var formatIndexRules = []formatIndexRule{
	{
		dataSuffixes: []string{".bam"},
		idxSuffixes:  []string{".bai", ".csi"},
	},
	{
		dataSuffixes: []string{".cram"},
		idxSuffixes:  []string{".crai"},
	},
	{
		dataSuffixes: []string{".vcf", ".vcf.gz", ".vcf.bgz", ".gvcf", ".gvcf.gz", ".gvcf.bgz", ".bcf"},
		idxSuffixes:  []string{".tbi", ".csi"},
	},
}

func destructiveRemovalBlocker(truncated, provenanceIncomplete, provenanceOnlineOnly bool) error {
	if truncated {
		return errLibraryTruncated()
	}
	if provenanceOnlineOnly {
		return errProvenanceIncomplete(true)
	}
	if provenanceIncomplete {
		return errProvenanceIncomplete(false)
	}
	return nil
}

func findAllowedRootForPath(normRoots []string, filePath string) (string, []string, bool) {
	if !filepath.IsAbs(filePath) || IsNetworkPath(filePath) || strings.ContainsRune(filePath, 0) {
		return "", nil, false
	}
	cleanPath := filepath.Clean(filePath)
	// normRoots is already sorted longest-first.
	for _, root := range normRoots {
		if IsNetworkPath(root) || cleanPath == root || !isPathWithinRoot(cleanPath, root) {
			continue
		}
		rel, err := filepath.Rel(root, cleanPath)
		if err != nil || rel == "" || rel == "." {
			continue
		}
		parts := strings.Split(filepath.ToSlash(rel), "/")
		valid := true
		for _, p := range parts {
			if p == "" || p == "." || p == ".." || strings.ContainsAny(p, "/\\\x00") {
				valid = false
				break
			}
		}
		if !valid {
			return "", nil, false
		}
		return root, parts, true
	}
	return "", nil, false
}

// VerifyRegularFileInRoots verifies filePath is a regular non-symlink file inside normRoots
// by walking every parent component without following symlinks or reparse links.
func VerifyRegularFileInRoots(filePath string, normRoots []string) (VerifiedFile, error) {
	root, parts, ok := findAllowedRootForPath(normRoots, filePath)
	if !ok {
		return VerifiedFile{}, errPathNotAllowed("Refusing to access a file outside allowed folders or through a symbolic link.")
	}
	parentFD, err := openDirPartsNoFollow(root, parts[:len(parts)-1])
	if err != nil {
		return VerifiedFile{}, errPathNotAllowed("Refusing to access a file outside allowed folders or through a symbolic link.")
	}
	defer parentFD.Close()

	base := parts[len(parts)-1]
	meta, serr := confined.StatChildNoFollow(parentFD, base)
	if serr != nil {
		return VerifiedFile{}, errPathNotAllowed("Refusing to access a file outside allowed folders or through a symbolic link.")
	}
	if meta.IsSymlink || !meta.IsRegular {
		return VerifiedFile{}, errPathNotAllowed("Refusing to access a symbolic link or non-regular file.")
	}
	return VerifiedFile{
		Root:  root,
		Parts: parts,
		Path:  filepath.Clean(filePath),
		Stamp: stampFromMeta(meta),
	}, nil
}

func openDirPartsNoFollow(root string, parts []string) (*os.File, error) {
	cur, err := confined.OpenDirNoFollow(root)
	if err != nil {
		return nil, err
	}
	for _, seg := range parts {
		next, oerr := confined.OpenChildDirNoFollow(cur, seg)
		_ = cur.Close()
		if oerr != nil {
			return nil, oerr
		}
		cur = next
	}
	return cur, nil
}

// UnlinkVerifiedFile performs the #2654 simplified direct verified unlink:
// derives containment root and relative parts from target.Path against normRoots,
// opens a pinned no-symlink parent directory handle, re-checks regular non-symlink type
// and exact FileStamp, and unlinks directly without quarantine staging.
func UnlinkVerifiedFile(target VerifiedFile, normRoots []string, expectedStamp *FileStamp) error {
	root, parts, ok := findAllowedRootForPath(normRoots, target.Path)
	if !ok || len(parts) == 0 {
		return errPathNotAllowed("Refusing to delete a file outside allowed folders.")
	}
	folderParts := parts[:len(parts)-1]
	name := parts[len(parts)-1]

	parentFD, err := openDirPartsNoFollow(root, folderParts)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return errLibraryChanged("The file changed before deletion. Refresh and review it again.")
		}
		return errPathNotAllowed("Refusing to delete a file outside allowed folders or through a symbolic link.")
	}
	defer parentFD.Close()

	confirm := func(meta confined.FileMeta) error {
		if meta.IsSymlink || !meta.IsRegular {
			return errPathNotAllowed("Refusing to delete a symbolic link or non-regular file.")
		}
		if expectedStamp == nil || !stampFromMeta(meta).sameGeneration(*expectedStamp) {
			return errLibraryChanged("The file changed before deletion. Refresh and review it again.")
		}
		return nil
	}

	if uerr := confined.UnlinkChildIfNoFollow(parentFD, name, confirm); uerr != nil {
		if _, ok := AsAPIError(uerr); ok {
			return uerr
		}
		if errors.Is(uerr, confined.ErrSymlink) || errors.Is(uerr, confined.ErrNotRegular) {
			return errPathNotAllowed("Refusing to delete a symbolic link or non-regular file.")
		}
		if errors.Is(uerr, os.ErrNotExist) {
			return errLibraryChanged("The file changed before deletion. Refresh and review it again.")
		}
		return errDeleteFailed(name, uerr)
	}
	return nil
}

func formatIndexCandidates(filePath string) []string {
	lower := strings.ToLower(filepath.Base(filePath))
	var suffixes []string
	for _, rule := range formatIndexRules {
		matched := false
		for _, ds := range rule.dataSuffixes {
			if strings.HasSuffix(lower, ds) {
				matched = true
				break
			}
		}
		if matched {
			suffixes = rule.idxSuffixes
			break
		}
	}
	if len(suffixes) == 0 {
		return nil
	}
	ext := filepath.Ext(filePath)
	stem := filePath[:len(filePath)-len(ext)]
	seen := make(map[string]struct{}, len(suffixes)*2)
	var out []string
	for _, sfx := range suffixes {
		for _, cand := range []string{filePath + sfx, stem + sfx} {
			if cand == filePath {
				continue
			}
			if _, dup := seen[cand]; dup {
				continue
			}
			seen[cand] = struct{}{}
			out = append(out, cand)
		}
	}
	return out
}

func protectedIndexKeys(retainedPaths []string, prot *catalogProtectionIndex) map[string]struct{} {
	protected := make(map[string]struct{}, len(retainedPaths)*2)
	for _, p := range retainedPaths {
		if p == "" {
			continue
		}
		protected[PathKey(p)] = struct{}{}
		for _, cand := range formatIndexCandidates(p) {
			protected[PathKey(cand)] = struct{}{}
		}
	}
	if prot != nil {
		for k := range prot.labPathKeys {
			protected[k] = struct{}{}
		}
		for k := range prot.excludedPathKeys {
			protected[k] = struct{}{}
		}
	}
	return protected
}

type diskOwnerRef struct {
	key string
	id  confined.ObjectID // Empty when unknown: only a complete ID may rule an owner out.
}

type dirOwnerCache map[string]map[string][]diskOwnerRef // dirPath -> sidecarKey -> owners (nil value means unreadable)

func dirSidecarOwners(root string, dirParts []string, dirPath string, cache dirOwnerCache) (map[string][]diskOwnerRef, bool) {
	if existing, ok := cache[dirPath]; ok {
		return existing, existing != nil
	}
	parentFD, err := openDirPartsNoFollow(root, dirParts)
	if err != nil {
		cache[dirPath] = nil
		return nil, false
	}
	defer parentFD.Close()

	ownersBySidecar := make(map[string][]diskOwnerRef)
	for {
		names, rerr := parentFD.Readdirnames(readDirBatchSize)
		for _, name := range names {
			sibling := filepath.Join(dirPath, name)
			cands := formatIndexCandidates(sibling)
			if len(cands) == 0 {
				continue
			}
			meta, serr := confined.StatChildNoFollow(parentFD, name)
			var owner diskOwnerRef
			if serr != nil {
				if errors.Is(serr, os.ErrNotExist) {
					continue
				}
				// Unreadable sibling fails closed with empty owner key/id (never in deletingKeys).
			} else {
				if meta.IsDir {
					continue
				}
				owner = diskOwnerRef{key: PathKey(sibling), id: meta.ObjectID()}
			}
			for _, cand := range cands {
				ck := PathKey(cand)
				ownersBySidecar[ck] = append(ownersBySidecar[ck], owner)
			}
		}
		if errors.Is(rerr, io.EOF) {
			break
		}
		if rerr != nil {
			cache[dirPath] = nil
			return nil, false
		}
	}
	cache[dirPath] = ownersBySidecar
	return ownersBySidecar, true
}

func hasOtherDiskOwner(
	cand VerifiedFile,
	deletingKeys map[string]struct{},
	deletingIDs map[confined.ObjectID]struct{},
	cache dirOwnerCache,
) bool {
	ownersBySidecar, ok := dirSidecarOwners(cand.Root, cand.Parts[:len(cand.Parts)-1], filepath.Dir(cand.Path), cache)
	if !ok {
		return true // Fail closed if directory cannot be inspected.
	}
	candKey := PathKey(cand.Path)
	candID := cand.Stamp.metaIdentity().ObjectID()
	owners := ownersBySidecar[candKey]
	for _, owner := range owners {
		if owner.key == candKey || (owner.id.Valid() && owner.id == candID) {
			continue
		}
		if owner.key != "" {
			if _, deleting := deletingKeys[owner.key]; deleting {
				continue
			}
		}
		if owner.id.Valid() {
			if _, deleting := deletingIDs[owner.id]; deleting {
				continue
			}
		}
		return true
	}
	return false
}

func verifiedIndexes(
	filePath string,
	normRoots []string,
	protectedKeys map[string]struct{},
	protectedIDs map[partialID]struct{},
	deletingKeys map[string]struct{},
	deletingIDs map[confined.ObjectID]struct{},
	regOrigins map[string]Origin,
	prot *catalogProtectionIndex,
	cache dirOwnerCache,
) []VerifiedFile {
	var out []VerifiedFile
	for _, cand := range formatIndexCandidates(filePath) {
		if _, isProt := protectedKeys[PathKey(cand)]; isProt {
			continue
		}
		vf, err := VerifyRegularFileInRoots(cand, normRoots)
		if err != nil {
			continue
		}
		vfID := fileIdentityFromStamp(vf.Stamp)
		if vfID.Valid() {
			if _, isProt := protectedIDs[vfID.partial()]; isProt {
				continue
			}
		}
		if prot.isProtectedLab(vf.Path, vfID) {
			continue
		}
		if regOrigins != nil && regOrigins[PathID(vf.Path)] == OriginLab {
			continue
		}
		if hasOtherDiskOwner(vf, deletingKeys, deletingIDs, cache) {
			continue
		}
		out = append(out, vf)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Path < out[j].Path })
	return out
}

func isDeletableFileOrigin(origin Origin) bool {
	return defaultLibraryPolicy.IsDeletableOrigin(string(origin))
}

func removableOutputsPlan(
	files []LibraryFile,
	locations map[string]string,
	stamps map[string]FileStamp,
	normRoots []string,
	regOrigins map[string]Origin,
	prot *catalogProtectionIndex,
) ([]LibraryRemovableFile, map[string][]sidecarStamp) {
	genIDs := make(map[string]struct{})
	for _, f := range files {
		if isDeletableFileOrigin(f.Origin) {
			genIDs[f.ID] = struct{}{}
		}
	}
	retained := make([]string, 0, len(locations))
	deletingKeys := make(map[string]struct{}, len(genIDs))
	deletingIDs := make(map[confined.ObjectID]struct{}, len(genIDs))
	protectedIDs := make(map[partialID]struct{}, len(locations))
	for fid, loc := range locations {
		st, hasSt := stamps[fid]
		id := fileIdentityFromStamp(st).partial()
		if _, isGen := genIDs[fid]; isGen {
			deletingKeys[PathKey(loc)] = struct{}{}
			if completeID, known := fileIdentityFromStamp(st).complete(); known {
				deletingIDs[completeID] = struct{}{}
			}
		} else {
			retained = append(retained, loc)
			if hasSt && id.Valid() {
				protectedIDs[id] = struct{}{}
			}
		}
	}
	protected := protectedIndexKeys(retained, prot)
	cache := make(dirOwnerCache)

	items := make([]LibraryRemovableFile, 0, len(genIDs))
	stampsByID := make(map[string][]sidecarStamp, len(genIDs))
	for _, f := range files {
		if !isDeletableFileOrigin(f.Origin) {
			continue
		}
		loc, ok := locations[f.ID]
		if !ok {
			continue
		}
		vf, err := VerifyRegularFileInRoots(loc, normRoots)
		if err != nil {
			continue
		}
		if prot.isProtectedLab(vf.Path, fileIdentityFromStamp(vf.Stamp)) {
			continue
		}
		sidecars := verifiedIndexes(loc, normRoots, protected, protectedIDs, deletingKeys, deletingIDs, regOrigins, prot, cache)
		scList := make([]sidecarStamp, len(sidecars))
		idxPaths := make([]string, len(sidecars))
		for i, sc := range sidecars {
			scList[i] = sidecarStamp{Path: sc.Path, Stamp: sc.Stamp}
			idxPaths[i] = sc.Path
		}
		stampsByID[f.ID] = scList
		items = append(items, LibraryRemovableFile{
			ID:        f.ID,
			Name:      f.Name,
			Path:      loc,
			SizeBytes: vf.Stamp.Size,
			Indexes:   idxPaths,
		})
	}
	return items, stampsByID
}

// computeRemovableOutputsVersion computes the SHA-256 optimistic-concurrency token for
// removable outputs confirmation.
func computeRemovableOutputsVersion(libraryVersion, personID string, sidecarStamps map[string][]sidecarStamp) string {
	encodedStamps := make(map[string]any, len(sidecarStamps))
	for fid, list := range sidecarStamps {
		arr := make([]any, len(list))
		for i, sc := range list {
			arr[i] = []any{sc.Path, sc.Stamp.reviewTuple()}
		}
		encodedStamps[fid] = arr
	}
	raw := encodePythonCanonicalJSON([]any{
		"removable-outputs",
		libraryVersion,
		personID,
		encodedStamps,
	})
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// PreviewRemovableOutputs implements GET /v1/library/people/{id}/removable-outputs.
func (s *Service) PreviewRemovableOutputs(ctx context.Context, personID string) (*LibraryRemovableOutputs, error) {
	if !personIDRe.MatchString(personID) {
		return nil, errNotFound("This person is no longer available.")
	}
	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	person := findPerson(inv.lib, personID)
	if person == nil {
		return nil, errNotFound("This person is no longer available.")
	}
	blocker := destructiveRemovalBlocker(inv.lib.Truncated, inv.provenanceIncomplete, inv.provenanceOnlineOnly)
	if blocker == nil {
		_, blocker = inv.discoverRemovalCatalogs(ctx, nil, personID)
	}
	items, sidecarStamps := removableOutputsPlan(person.Files, inv.locations, inv.stamps, inv.normRoots, inv.reg.Origins, inv.prot)
	return &LibraryRemovableOutputs{
		Version:            computeRemovableOutputsVersion(inv.lib.Version, personID, sidecarStamps),
		DestructiveAllowed: inv.opts.AllowDestructive && blocker == nil,
		Files:              items,
	}, nil
}

// DeleteOutputs implements POST /v1/library/outputs/delete:
// desktop-only direct verified deletion of generated outputs with optimistic concurrency,
// lab-file protection, symlink/out-of-scope refusal, and immediate cache invalidation.
// When PersonID and a PreviewRemovableOutputs plan token are supplied, reviewed sidecar
// indexes bound by that token are verified and unlinked; when only the ordinary library
// version is supplied, unreviewed sidecars are left untouched.
func (s *Service) DeleteOutputs(ctx context.Context, req DeleteOutputsRequest) (*DeleteOutputsResult, error) {
	if !validLibraryVersion(req.Version) {
		return nil, errUsage("Expected a library version and confirmed file IDs.")
	}
	if !req.Confirmed {
		return nil, errUsage("Confirm this library change first.")
	}
	if err := validateFileIDs(req.FileIDs); err != nil {
		return nil, err
	}
	if req.PersonID != "" && !personIDRe.MatchString(req.PersonID) {
		return nil, errNotFound("This person is no longer available.")
	}

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if !s.AllowDestructive() {
		return nil, errDestructiveDisabled()
	}
	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}

	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	if !inv.opts.AllowDestructive {
		return nil, errDestructiveDisabled()
	}
	if stateDirInRoots(inv.opts.RegistryPath, inv.scanRoots) {
		return nil, errLibraryReadOnly("Library edits need state outside the genome folders.")
	}
	var reviewedPersonID string
	if req.Version != inv.lib.Version {
		reviewedPersonID = req.PersonID
	}
	inv, release, err := s.lockRemoval(ctx, inv, req.FileIDs, reviewedPersonID, false)
	if err != nil {
		return nil, err
	}
	defer release()
	if blocker := destructiveRemovalBlocker(inv.lib.Truncated, inv.provenanceIncomplete, inv.provenanceOnlineOnly); blocker != nil {
		return nil, blocker
	}
	// Build candidate file map (scoped to PersonID if provided, else all listed files)
	// and verify whether req.Version is a sidecar-binding plan token or ordinary library version.
	candidateFiles := make(map[string]LibraryFile)
	var expectedSidecars map[string][]sidecarStamp
	deleteSidecars := false
	if req.PersonID != "" {
		person := findPerson(inv.lib, req.PersonID)
		if person == nil {
			if req.Version == inv.lib.Version {
				return nil, errNotFound("This person is no longer available.")
			}
			return nil, errLibraryChanged("")
		}
		_, sidecarStamps := removableOutputsPlan(person.Files, inv.locations, inv.stamps, inv.normRoots, inv.reg.Origins, inv.prot)
		previewVersion := computeRemovableOutputsVersion(inv.lib.Version, req.PersonID, sidecarStamps)
		switch req.Version {
		case previewVersion:
			deleteSidecars = true
			expectedSidecars = sidecarStamps
		case inv.lib.Version:
			deleteSidecars = false
		default:
			return nil, errLibraryChanged("")
		}
		for _, f := range person.Files {
			candidateFiles[f.ID] = f
		}
	} else {
		if req.Version != inv.lib.Version {
			return nil, errLibraryChanged("")
		}
		for _, p := range inv.lib.People {
			for _, f := range p.Files {
				candidateFiles[f.ID] = f
			}
		}
		for _, f := range inv.lib.Unassigned {
			candidateFiles[f.ID] = f
		}
	}

	if err := inv.preflightRemoval("", nil); err != nil {
		return nil, err
	}
	deleted, err := deleteVerifiedOutputsLocked(
		s.cancellableUnlink(ctx, inv),
		inv.checkCatalogAliases,
		req.FileIDs,
		candidateFiles,
		inv.locations,
		inv.stamps,
		inv.normRoots,
		inv.reg.Origins,
		inv.prot,
		inv.opts.AllowDestructive,
		deleteSidecars,
		expectedSidecars,
		req.FileStamps,
	)
	if len(deleted) == 0 {
		return nil, err
	}
	res := &DeleteOutputsResult{Deleted: deleted, Version: inv.lib.Version, RefreshRequired: true}
	cleanup, cancel := removalCleanupContext(ctx)
	defer cancel()
	catalogErr := inv.reconcileDeletedOutputs(cleanup, deleted)
	persistErr := s.persistOutputDeletion(cleanup, inv)
	if err != nil {
		return res, errors.Join(err, catalogErr, persistErr)
	}
	// All requested unlinks committed; cleanup or refresh failure must not invite a retry.
	if catalogErr != nil || persistErr != nil {
		return res, nil
	}
	fresh, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return res, nil
	}
	res.Version = fresh.lib.Version
	res.RefreshRequired = false
	return res, nil
}

func (s *Service) persistOutputDeletion(ctx context.Context, inv *mutationInventory) error {
	var writeErr error
	if inv.opts.RegistryPath != "" {
		inv.reg.Registration = nil
		inv.reg.Revision = newHexToken16()
		writeErr = inv.writeRegistry(ctx)
	}
	return errors.Join(writeErr, s.invalidateCacheDurable())
}

// deleteVerifiedOutputsLocked validates every requested file and sidecar before unlinking any.
func deleteVerifiedOutputsLocked(
	unlink func(VerifiedFile, []string, *FileStamp) error,
	checkCatalogs func([]string) error,
	fileIDs []string,
	candidateFiles map[string]LibraryFile,
	locations map[string]string,
	stamps map[string]FileStamp,
	normRoots []string,
	regOrigins map[string]Origin,
	prot *catalogProtectionIndex,
	allowDestructive bool,
	deleteSidecars bool,
	expectedSidecars map[string][]sidecarStamp,
	explicitStamps map[string][5]int64,
) ([]string, error) {
	if !allowDestructive {
		return nil, errDestructiveDisabled()
	}

	deleteSet := make(map[string]struct{}, len(fileIDs))
	for _, fid := range fileIDs {
		deleteSet[fid] = struct{}{}
	}
	for id := range explicitStamps {
		if _, requested := deleteSet[id]; !requested {
			return nil, errLibraryChanged("")
		}
	}
	retained := make([]string, 0, len(locations))
	deletingKeys := make(map[string]struct{}, len(fileIDs))
	deletingIDs := make(map[confined.ObjectID]struct{}, len(fileIDs))
	protectedIDs := make(map[partialID]struct{}, len(locations))
	for fid, loc := range locations {
		st, hasSt := stamps[fid]
		id := fileIdentityFromStamp(st).partial()
		if _, deleting := deleteSet[fid]; deleting {
			deletingKeys[PathKey(loc)] = struct{}{}
			if completeID, known := fileIdentityFromStamp(st).complete(); known {
				deletingIDs[completeID] = struct{}{}
			}
		} else {
			retained = append(retained, loc)
			if hasSt && id.Valid() {
				protectedIDs[id] = struct{}{}
			}
		}
	}
	protected := protectedIndexKeys(retained, prot)
	ownerCache := make(dirOwnerCache)

	type plannedTarget struct {
		file  VerifiedFile
		stamp FileStamp
	}
	planOrder := make([]string, 0, len(fileIDs)*2)
	planByKey := make(map[string]plannedTarget, len(fileIDs)*2)

	addToPlan := func(vf VerifiedFile, expected FileStamp) error {
		if !vf.Stamp.sameGeneration(expected) {
			return errLibraryChanged("")
		}
		key := PathKey(vf.Path)
		if existing, exists := planByKey[key]; exists {
			if !existing.stamp.sameGeneration(expected) {
				return errLibraryChanged("The file changed before deletion. Refresh and review it again.")
			}
			return nil
		}
		planByKey[key] = plannedTarget{file: vf, stamp: expected}
		planOrder = append(planOrder, key)
		return nil
	}

	for _, fid := range fileIDs {
		f, exists := candidateFiles[fid]
		if !exists {
			return nil, errNotFound("This generated output is no longer available.")
		}
		if err := defaultLibraryPolicy.RequireDeletableOrigin(string(f.Origin)); err != nil {
			return nil, errLabFileProtected(f.Name)
		}
		loc, hasLoc := locations[fid]
		if !hasLoc || loc == "" {
			return nil, errNotFound("This generated output is no longer available.")
		}
		verified, err := VerifyRegularFileInRoots(loc, normRoots)
		if err != nil {
			return nil, err
		}
		if prot.isProtectedLab(verified.Path, fileIdentityFromStamp(verified.Stamp)) {
			return nil, errLabFileProtected(f.Name)
		}
		expected, hasStamp := stamps[fid]
		if !hasStamp {
			return nil, errLibraryChanged("The file changed before deletion. Refresh and review it again.")
		}
		// The optional signed wire tuple cannot prove a full ReFS ID.
		if explicitStamps != nil {
			if reqStamp, ok := explicitStamps[fid]; ok && (verified.Stamp.Ino128 != "" || verified.Stamp.PythonTuple() != reqStamp) {
				return nil, errLibraryChanged("The file changed before deletion. Refresh and review it again.")
			}
		}
		if err := addToPlan(verified, expected); err != nil {
			return nil, err
		}

		if !deleteSidecars {
			continue
		}

		sidecars := verifiedIndexes(loc, normRoots, protected, protectedIDs, deletingKeys, deletingIDs, regOrigins, prot, ownerCache)
		if expectedSidecars != nil {
			var filteredExp []sidecarStamp
			for _, sc := range expectedSidecars[fid] {
				if _, isProt := protected[PathKey(sc.Path)]; !isProt && !prot.isProtectedLab(sc.Path, fileIdentityFromStamp(sc.Stamp)) {
					filteredExp = append(filteredExp, sc)
				}
			}
			sort.Slice(filteredExp, func(i, j int) bool { return filteredExp[i].Path < filteredExp[j].Path })
			if len(sidecars) != len(filteredExp) {
				return nil, errLibraryChanged("The file changed before deletion. Refresh and review it again.")
			}
			for i := range sidecars {
				if sidecars[i].Path != filteredExp[i].Path || !sidecars[i].Stamp.sameGeneration(filteredExp[i].Stamp) {
					return nil, errLibraryChanged("The file changed before deletion. Refresh and review it again.")
				}
			}
		}

		for _, sc := range sidecars {
			if err := addToPlan(sc, sc.Stamp); err != nil {
				return nil, err
			}
		}
	}

	if checkCatalogs != nil {
		if err := checkCatalogs(planOrder); err != nil {
			return nil, err
		}
	}
	deleted := make([]string, 0, len(planOrder))
	for _, key := range planOrder {
		target := planByKey[key]
		st := target.stamp
		if err := unlink(target.file, normRoots, &st); err != nil {
			return deleted, err
		}
		deleted = append(deleted, target.file.Path)
	}
	return deleted, nil
}

// CheckPathsNotLabProtected verifies that none of the given source paths are catalogued
// lab originals (origin == "lab" in genome-config.toml or library.json, including (dev, ino)
// hardlink/case aliases) and that all paths reside within allowed roots, matching #2652.
// Fails closed if the library scan is truncated or catalog provenance is unreadable/online-only.
func (s *Service) CheckPathsNotLabProtected(ctx context.Context, paths []string) error {
	if len(paths) == 0 {
		return nil
	}
	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return err
	}
	if blocker := destructiveRemovalBlocker(inv.lib.Truncated, inv.provenanceIncomplete, inv.provenanceOnlineOnly); blocker != nil {
		return blocker
	}

	for _, rawPath := range paths {
		vf, verr := VerifyRegularFileInRoots(rawPath, inv.normRoots)
		if verr != nil {
			return verr
		}
		vfID := fileIdentityFromStamp(vf.Stamp)
		if inv.prot.isProtectedLab(vf.Path, vfID) {
			return errLabFileProtected(filepath.Base(vf.Path))
		}
		if inv.reg != nil && inv.reg.Origins[PathID(vf.Path)] == OriginLab {
			return errLabFileProtected(filepath.Base(vf.Path))
		}
	}
	return nil
}

// Reconcile only successful unlinks, including any sidecars completed before a failure.
func (inv *mutationInventory) reconcileDeletedOutputs(ctx context.Context, deleted []string) error {
	delKeys := make(map[string]struct{}, len(deleted))
	for _, path := range deleted {
		delKeys[PathKey(path)] = struct{}{}
		fid := PathID(path)
		delete(inv.reg.Assignments, fid)
		delete(inv.reg.Visibility, fid)
		delete(inv.reg.Origins, fid)
		dropFileFromAllRegistryPrimaries(fid, inv.reg)
	}
	var errs []error
	// Mutate every writing view, but attempt the shared replacement only once.
	saved := map[*os.File]*FileStamp{}
	for _, ov := range inv.allOverlays {
		if ov == nil || ov.Folder == "" || ov.Malformed || ov.ConfigOnlineOnly {
			continue
		}
		var affected []string
		for _, cf := range ov.Files {
			if _, hit := delKeys[PathKey(cf.Path)]; hit {
				affected = append(affected, cf.Path)
			}
		}
		for _, path := range ov.PrimaryBySlot {
			if _, hit := delKeys[PathKey(path)]; hit {
				affected = append(affected, path)
			}
		}
		if len(affected) == 0 || !isAuthorizedCatalogDir(ov.Folder, inv.normRoots, inv.normMG) {
			continue
		}
		if !removeFilesFromEntry(ov, affected) {
			continue
		}
		lock := inv.catalogLock(ov)
		if lock == nil {
			errs = append(errs, errLibraryChanged(""))
			continue
		}
		if _, attempted := saved[lock]; attempted {
			continue
		}
		saved[lock] = nil
		if err := inv.removalLocks.writeGenomeConfigConfined(ctx, ov, inv.isOnlineOnly, nil); err != nil {
			errs = append(errs, err)
			continue
		}
		saved[lock] = ov.ConfigStamp
	}
	// A subsequent person save must compare against the cleanup replacement.
	for _, ov := range inv.allOverlays {
		if ov == nil {
			continue
		}
		if stamp := saved[inv.catalogLock(ov)]; stamp != nil {
			ov.ConfigStamp = stamp
		}
	}
	return errors.Join(errs...)
}

func isAuthorizedCatalogDir(dirPath string, normRoots []string, normMG string) bool {
	return isDirInAllowedRoots(dirPath, effectiveScanRoots(normRoots, normMG))
}

func isDirInAllowedRoots(dirPath string, normRoots []string) bool {
	if !filepath.IsAbs(dirPath) || IsNetworkPath(dirPath) || strings.ContainsRune(dirPath, 0) {
		return false
	}
	clean := filepath.Clean(dirPath)
	for _, root := range normRoots {
		if isPathWithinRoot(clean, root) {
			if fd, err := confined.OpenDirNoFollow(clean); err == nil {
				_ = fd.Close()
				return true
			}
			return false
		}
	}
	return false
}
