/** igv 3.8.10 needs an end sentinel to read the final BGZF block of an indexed FASTA. */
export function readFinalFastaBlock(code) {
  const patches = [
    // The early return for a query starting in the final block also needs the sentinel.
    ["if(t>this.compressedIndex[r][1])return[r];", "if(t>this.compressedIndex[r][1])return[r,-1];"],
    // readSequence passes an inclusive end byte, so a block starting there must also be read.
    ["if(this.compressedIndex[t][1]>=e)break}const l=i[i.length-1];return l===this.compressedIndex.length-1&&this.compressedIndex[l][1]<e",
      "if(this.compressedIndex[t][1]>e)break}const l=i[i.length-1];return l===this.compressedIndex.length-1&&this.compressedIndex[l][1]<=e"],
    // Unlike the HTTP reader, IGV's File reader needs an explicit size rather than a range ending at EOF.
    ["else o=await Rr.loadArrayBuffer(this.file,Eo(this.config,{range:{start:s}}));const a=await er(o)",
      "else o=await Rr.loadArrayBuffer(this.file,Eo(this.config,{range:{start:s,size:typeof this.file.size===\"number\"?this.file.size-s:void 0}}));const a=await er(o)"],
  ];
  for (const [before, after] of patches) {
    if (code.split(before).length !== 2) {
      throw new Error("Review the igv BGZF FASTA patch before changing the pinned distribution.");
    }
    code = code.replace(before, after);
  }
  return code;
}
