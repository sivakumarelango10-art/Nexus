import { describe, expect, it } from "vitest";

import { isRepoName } from "../src/lib/use-query-param";

describe("a repository in the address", () => {
  it("accepts owner/name", () => {
    for (const ok of ["acme/lumen-ai", "a.b/c_d", "Owner-1/Repo.js"]) {
      expect(isRepoName(ok), ok).toBe(true);
    }
  });
  it("refuses anything that could reach another API path", () => {
    for (const bad of ["../autonomy?x=", "a/..", "./b", "a", "a/b/c", "a/b?x=1", "a/b#c", "", "a b/c"]) {
      expect(isRepoName(bad), bad).toBe(false);
    }
  });
});
