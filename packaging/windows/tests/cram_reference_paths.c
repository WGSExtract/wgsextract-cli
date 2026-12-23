#include "htslib/hts.h"
#include "htslib/sam.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define CHECK(expression) do { \
    if (!(expression)) { \
        fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #expression); \
        exit(1); \
    } \
} while (0)

static const char reference[] = "ACGTTGCAAGTCGATCGGTCACGTACCTGTCA";
static const char record[] =
    "read\t0\tref\t1\t60\t16M\t*\t0\t0\tACGTTGCAAGTCGATC\tIIIIIIIIIIIIIIII";

static void write_cram(void) {
    FILE *fasta = fopen("reference.fa", "w");
    CHECK(fasta && fprintf(fasta, ">ref\n%s\n", reference) > 0);
    CHECK(fclose(fasta) == 0);

    kstring_t text = KS_INITIALIZE, line = KS_INITIALIZE;
    CHECK(ksprintf(&text, "@SQ\tSN:ref\tLN:%zu\n", strlen(reference)) > 0);
    sam_hdr_t *header = sam_hdr_parse(text.l, text.s);
    bam1_t *read = bam_init1();
    CHECK(header && read && kputs(record, &line) > 0);
    CHECK(sam_parse1(&line, header, read) == 0);

    samFile *out = sam_open("reads.cram", "wc");
    CHECK(out && hts_set_opt(out, CRAM_OPT_EMBED_REF, 0) == 0);
    CHECK(hts_set_fai_filename(out, "reference.fa") == 0);
    CHECK(sam_hdr_write(out, header) == 0 && sam_write1(out, header, read) >= 0);
    CHECK(sam_close(out) == 0);
    bam_destroy1(read);
    sam_hdr_destroy(header);
    ks_free(&line);
    ks_free(&text);
}

static void read_cram(const char *expected_uri, int missing_reference) {
    samFile *in = sam_open("reads.cram", "r");
    CHECK(in && hts_set_opt(in, CRAM_OPT_DECODE_MD, 0) == 0);
    sam_hdr_t *header = sam_hdr_read(in);
    bam1_t *read = bam_init1();
    kstring_t tag = KS_INITIALIZE, decoded = KS_INITIALIZE;
    CHECK(header && read);
    CHECK(sam_hdr_find_tag_id(header, "SQ", "SN", "ref", "UR", &tag) == 0);
    CHECK(strcmp(tag.s, expected_uri) == 0);
    int status = sam_read1(in, header, read);
    if (missing_reference) {
        CHECK(status < -1);
    } else {
        CHECK(status >= 0 && sam_format1(header, read, &decoded) >= 0);
        CHECK(strcmp(decoded.s, record) == 0);
        CHECK(sam_read1(in, header, read) == -1);
    }
    ks_free(&decoded);
    ks_free(&tag);
    bam_destroy1(read);
    sam_hdr_destroy(header);
    CHECK(sam_close(in) == 0);
}

static void populate_cache(void) {
    unsigned char digest[16];
    char md5[33];
    hts_md5_context *state = hts_md5_init();
    CHECK(state);
    hts_md5_update(state, reference, strlen(reference));
    hts_md5_final(digest, state);
    hts_md5_destroy(state);
    hts_md5_hex(md5, digest);

    kstring_t path = KS_INITIALIZE;
    CHECK(mkdir("cache", 0700) == 0);
    CHECK(ksprintf(&path, "cache/%.2s", md5) > 0 && mkdir(path.s, 0700) == 0);
    CHECK(kputs("/%", &path) > 0 && mkdir(path.s, 0700) == 0);
    CHECK(ksprintf(&path, "/%s", md5 + 2) > 0);
    FILE *raw = fopen(path.s, "w");
    CHECK(raw && fputs(reference, raw) >= 0 && fclose(raw) == 0);
    ks_free(&path);
}

int main(void) {
    char *cwd = getcwd(NULL, 0);
    kstring_t uri = KS_INITIALIZE, cache = KS_INITIALIZE;
    CHECK(cwd && strlen(cwd) > 1100);
    CHECK(ksprintf(&uri, "%s/reference.fa", cwd) > 0);
    CHECK(ksprintf(&cache, "%s/cache/%%2s/%%", cwd) > 0);
    free(cwd);
    CHECK(setenv("REF_PATH", "no-search", 1) == 0);
    CHECK(setenv("REF_CACHE", cache.s, 1) == 0);

    write_cram();
    CHECK(unlink("reference.fa.fai") == 0);
    read_cram(uri.s, 0); /* Cache miss; the header URI leads to a rebuilt index. */
    CHECK(unlink("reference.fa.fai") == 0 && unlink("reference.fa") == 0);
    read_cram(uri.s, 1); /* Both the index and its reference are absent. */
    populate_cache();
    read_cram(uri.s, 0); /* Only the MD5 cache with the literal trailing % exists. */

    ks_free(&cache);
    ks_free(&uri);
    puts("CRAM reference paths: UR, missing index/reference, and trailing % in REF_CACHE passed");
    return 0;
}
