const cloudFolder = /^(?:onedrive(?: - .+)?|dropbox(?: \(.+\)|-.+)?|google drive(?: - .+)?|googledrive(?:-.+)?|icloud ?drive)$/;

export interface CloudStorageAliases {
    home: string;
    folders: string[];
}

/** Match familiar sync folders without opening the configured path. */
export function looksCloudSynced(value: string): boolean {
    const parts: string[] = [];
    for (const part of value.toLowerCase().split(/[\\/]+/)) {
        if (part === "..") {
            parts.pop();
        }
        else if (part && part !== ".") {
            parts.push(part);
        }
    }
    return parts.some((part, index) => cloudFolder.test(part) ||
        (parts[index - 1] === "library" && (part === "mobile documents" || part === "cloudstorage")));
}
