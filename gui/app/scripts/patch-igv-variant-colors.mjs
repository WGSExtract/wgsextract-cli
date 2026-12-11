/** igv 3.8.10 colors VCF sample genotype rows with fixed homvar/hetvar colors
 * regardless of the underlying base. Use the browser's nucleotideColors (same
 * A/C/G/T palette as the reference sequence and BAM/CRAM reads) for SNV calls,
 * splitting heterozygous SNVs top/bottom by their two alleles.
 * Patch the pinned distribution at build time; fail closed when upstream changes.
 */
export function colorVcfGenotypesByBase(code) {
  const before =
    'o.genotype?t.fillStyle=l?this.noCallColor:c?this.homrefColor:a?this.homvarColor:this.hetvarColor:t.fillStyle=this.noGenotypeColor,t.fillRect(h,s,u,i)';
  const after =
    'if(!o.genotype){t.fillStyle=this.noGenotypeColor,t.fillRect(h,s,u,i)}else if(l){t.fillStyle=this.noCallColor,t.fillRect(h,s,u,i)}else if(c){t.fillStyle=this.homrefColor,t.fillRect(h,s,u,i)}else{const d=this.browser&&this.browser.nucleotideColors,f=d&&"string"==typeof p.referenceBases&&1===p.referenceBases.length?[p.referenceBases,...("string"==typeof p.alternateBases?p.alternateBases.split(","):Array.isArray(p.alternateBases)?p.alternateBases:[])]:null,m=f&&o.genotype.map(t=>{const e=f[t];return"string"==typeof e&&1===e.length?d[e.toUpperCase()]:null});if(a&&m&&m[0]){t.fillStyle=m[0],t.fillRect(h,s,u,i)}else if(!a&&m&&m.length>=2&&m[0]&&m[1]){const e=i/2;t.fillStyle=m[0],t.fillRect(h,s,u,e),t.fillStyle=m[1],t.fillRect(h,s+e,u,i-e)}else{t.fillStyle=a?this.homvarColor:this.hetvarColor,t.fillRect(h,s,u,i)}}';
  if (code.split(before).length !== 2) {
    throw new Error("Review the igv VCF base-color patch before changing the pinned distribution.");
  }
  return code.replace(before, after);
}
