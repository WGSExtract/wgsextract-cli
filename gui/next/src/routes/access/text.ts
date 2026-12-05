export const accessText = {
  viewer: {
    title: "Genome viewer",
    intro: "Look at aligned reads and variant calls against the reference sequence.",
    demo: "Opening local genome files is available in the installed app, not in this preview.",
    readTitle: "How to read it",
    read: "The coloured strip at the top is the reference sequence, one colour per base. In a BAM or CRAM, the depth graph shows how many reads cover each position. Each grey bar below it is one read. Colour on a read marks a base that differs from the reference. A VCF shows calls, not reads.",
    controls: "Scroll or drag to move, use + and − to zoom, and click a read for its details.",
    readsLesson: "Learn about reads and depth",
    data: "Choose an indexed BAM, CRAM or compressed VCF from your Library. The viewer matches it to an installed reference and reads only the region you’re looking at.",
    tracks: "Library tracks",
    noTracks: "No BAM, CRAM or VCF files are available in your Library.",
    choose: "Choose files manually",
    loading: "Checking the file, index and matching reference…",
    local: "Reads and calls stay on this computer.",
    reference: "Local reference",
    person: "Person",
    presets: "Jump to",
    startPosition: "Starting position",
    showTrack: "Show track for ",
    locus: "Viewer position",
    go: "Go",
    zoomIn: "Zoom in",
    zoomOut: "Zoom out",
    annotations: "Optional annotation notices",
    back: "Back to genome viewer",
    backTo: (context: string) => `Back to ${context}`,
    backToResult: "Back to result",
    view: "View",
    viewFile: (name: string) => `Open ${name} in genome viewer`,
    retry: "Try again",
    add: "Add files",
    library: "Check Library",
    references: "Reference data",
    repair: "Review index repair",
    indexTool: "Open the index tool",
    setupTools: "Check installed tools",
    problems: {
      trackMissing:
        "This file was moved, removed or is no longer listed. Find the file and add it to the Library again.",
      trackChanged: "This file changed since the job finished. Check the current file in the Library instead.",
      trackDenied: "The file or its index is outside the allowed folders. Check the allowed folders in Settings.",
      trackUnavailable: "This track is not ready to open yet.",
      indexMissing: "This file has no index. Make an index beside the file so the viewer can jump to a region.",
      referenceMissing:
        "No matching indexed reference was found on this computer. A CRAM needs the exact reference used to create it.",
      referenceUnverified:
        "The installed reference could not be verified against this file. Check its sequence dictionary as well as the FASTA index.",
      referenceIndexMissing: "The matching reference FASTA needs an index.",
      referenceCompressedIndexMissing: "The matching compressed reference FASTA needs its compression index.",
      unsupportedFile:
        "The viewer reads BAM, CRAM and BGZF-compressed VCF files. Use an indexed copy in one of these formats.",
      headerToolMissing: "The local tool could not read this file’s header. Check the file and your installed tools.",
      libraryUnavailable: "The viewer couldn’t open this track. Try again, or check it in the Library.",
    },
  },
  phone: {
    title: "Phone access",
    intro:
      "Check on jobs and start them from a phone or tablet on the same network, while this computer does the work.",
    unavailable: "Not available yet",
    explanation:
      "This app does not have a phone pairing gateway. You can still view and manage jobs on this computer. The CLI’s separately configured remote listener is not phone pairing.",
    safeguards: "What phone pairing would require",
    connection:
      "An encrypted connection through a separate gateway, off by default. The analysis server would stay on this computer. Use a trusted local or private network, with no public port forwarding or cloud relay.",
    approval:
      "Approval on this computer for a short-lived pairing code, with the computer’s certificate fingerprint and a separate, revocable key for each phone.",
    permissions:
      "View results and jobs. Starting or cancelling jobs would need permission for that device. A phone could not delete files without desktop approval, change settings, or transfer genome files.",
    log: "An access log and immediate revocation when a device is removed. Phone access would turn off after seven days with no device connecting.",
  },
};

export type DesktopAccessPage = keyof typeof accessText;
