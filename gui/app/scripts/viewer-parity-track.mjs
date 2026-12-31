export async function hideAlignmentTrack(track, alignmentTrack) {
    await alignmentTrack.waitFor({ state: "visible" });
    await track.uncheck();
    await alignmentTrack.waitFor({ state: "hidden" });
}
