export const accessText = {
  viewer: {
    title: "Genome viewer",
    intro: "Look at aligned reads and variant calls against the reference sequence.",
    open: "Open genome viewer",
    demo: "Opening local genome files is available in the installed app, not in this preview.",
    readTitle: "How to read it",
    read: "The coloured strip at the top is the reference sequence, one colour per base. The depth graph below it shows how many reads cover each position. Colour in the graph marks bases that differ from the reference.",
    controls: "Scroll or drag to move, use + and − to zoom, and click a read for its details.",
    data: "Choose an indexed local BAM, CRAM or VCF and the matching reference. The viewer opens in this window; its Back link returns here.",
  },
  phone: {
    title: "Phone access",
    intro: "Check on jobs and start them from a phone or tablet on the same network, while this computer does the work.",
    unavailable: "Not available yet",
    explanation: "This app does not have a phone pairing gateway. You can still view and manage jobs on this computer. The CLI’s separately configured remote listener is not phone pairing.",
    safeguards: "What phone pairing would require",
    connection: "An encrypted connection through a separate gateway, off by default. The analysis server would stay on this computer. Use a trusted local or private network, with no public port forwarding or cloud relay.",
    approval: "Approval on this computer for a short-lived pairing code, with the computer’s certificate fingerprint and a separate, revocable key for each phone.",
    permissions: "View results and jobs. Starting or cancelling jobs would need permission for that device. A phone could not delete files without desktop approval, change settings, or transfer genome files.",
    log: "An access log and immediate revocation when a device is removed. Phone access would turn off after seven days with no device connecting.",
  },
};

export type DesktopAccessPage = keyof typeof accessText;
