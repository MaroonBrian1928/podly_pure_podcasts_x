/** Link that opens a feed and scrolls to one of its episodes. */
export const episodeLink = (feedId: number, guid: string) =>
  `/feeds/${feedId}?episode=${encodeURIComponent(guid)}`;

/** Stable DOM id for an episode row; guids can hold characters ids shouldn't. */
export const episodeDomId = (guid: string) =>
  `episode-${guid.replace(/[^A-Za-z0-9_-]/g, (c) => `_${c.charCodeAt(0).toString(16)}_`)}`;
