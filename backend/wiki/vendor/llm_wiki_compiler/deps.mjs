// atomicstrata/llm-wiki-compiler 23d12ca61c5c8f78e815fa0329ec7a25361f21f7 · MIT · see LICENSE
// 本地撤回专用。新增贡献按已有页号精确匹配。由 scripts/package_withdrawal.mjs 生成。

// src/compiler/deps.ts
function buildConceptToSourcesMap(sources) {
  const conceptMap = /* @__PURE__ */ new Map();
  for (const [sourceFile, entry] of Object.entries(sources)) {
    for (const slug of entry.concepts) {
      const existing = conceptMap.get(slug);
      if (existing) {
        existing.push(sourceFile);
      } else {
        conceptMap.set(slug, [sourceFile]);
      }
    }
  }
  return conceptMap;
}
function filesByStatus(changes, ...statuses) {
  const statusSet = new Set(statuses);
  return new Set(
    changes.filter((c) => statusSet.has(c.status)).map((c) => c.file)
  );
}
function knownCoOwners(sourceFile, state, conceptMap) {
  const concepts = state.sources[sourceFile]?.concepts ?? [];
  return concepts.flatMap((slug) => conceptMap.get(slug) ?? []);
}
function expandSharedOwnerClosure(state, seeds, excluded, initialAffected = []) {
  const conceptMap = buildConceptToSourcesMap(state.sources);
  const affected = new Set(
    [...initialAffected].filter((file) => !excluded.has(file))
  );
  const queue = [...seeds, ...affected];
  const visited = /* @__PURE__ */ new Set();
  for (let index = 0; index < queue.length; index += 1) {
    const sourceFile = queue[index];
    if (visited.has(sourceFile)) continue;
    visited.add(sourceFile);
    for (const contributor of knownCoOwners(sourceFile, state, conceptMap)) {
      if (excluded.has(contributor) || affected.has(contributor)) continue;
      affected.add(contributor);
      queue.push(contributor);
    }
  }
  return [...affected];
}
function findAffectedSources(state, directChanges, allDetected = directChanges) {
  const changedFiles = filesByStatus(directChanges, "new", "changed");
  const deletedFiles = filesByStatus(directChanges, "deleted");
  const detectedDeletions = filesByStatus(allDetected, "deleted");
  const conceptMap = buildConceptToSourcesMap(state.sources);
  const excluded = /* @__PURE__ */ new Set([...changedFiles, ...deletedFiles, ...detectedDeletions]);
  const frozenOwners = findSlugOwners(
    new Set(state.frozenSlugs ?? []),
    conceptMap,
    [excluded]
  );
  return expandSharedOwnerClosure(
    state,
    excluded,
    excluded,
    frozenOwners
  );
}
function findReconciliationSlugs(state, changes) {
  const reconciliation = new Set(state.frozenSlugs ?? []);
  const deletedFiles = new Set(
    changes.filter((c) => c.status === "deleted").map((c) => c.file)
  );
  const conceptMap = buildConceptToSourcesMap(state.sources);
  for (const file of deletedFiles) {
    const entry = state.sources[file];
    if (!entry) continue;
    for (const slug of entry.concepts) {
      const owners = conceptMap.get(slug) ?? [];
      if (owners.some((owner) => !deletedFiles.has(owner))) reconciliation.add(slug);
    }
  }
  return reconciliation;
}
function collectFreshSlugs(extractions, state) {
  const freshSlugs = /* @__PURE__ */ new Set();
  for (const result of extractions) {
    const oldConcepts = new Set(state.sources[result.sourceFile]?.concepts ?? []);
    for (const c of result.concepts) {
      const slug = c.concept;
      if (!oldConcepts.has(slug)) freshSlugs.add(slug);
    }
  }
  return freshSlugs;
}
function findSlugOwners(slugs, conceptMap, excludeSets) {
  const affected = /* @__PURE__ */ new Set();
  for (const slug of slugs) {
    const owners = conceptMap.get(slug);
    if (!owners) continue;
    for (const owner of owners) {
      const isExcluded = excludeSets.some((s) => s.has(owner));
      if (!isExcluded) affected.add(owner);
    }
  }
  return Array.from(affected);
}
function findLateAffectedSources(extractions, state, allChanges, alreadyExtracted = /* @__PURE__ */ new Set(), allDetected = allChanges) {
  const compilingFiles = filesByStatus(allChanges, "new", "changed");
  for (const file of alreadyExtracted) compilingFiles.add(file);
  const deletedFiles = filesByStatus(allDetected, "deleted");
  const conceptMap = buildConceptToSourcesMap(state.sources);
  const freshSlugs = collectFreshSlugs(extractions, state);
  const excluded = /* @__PURE__ */ new Set([...compilingFiles, ...deletedFiles]);
  const discovered = findSlugOwners(freshSlugs, conceptMap, [excluded]);
  return expandSharedOwnerClosure(state, discovered, excluded, discovered);
}
function findSharedConcepts(sourceFile, state) {
  const shared = /* @__PURE__ */ new Set();
  const sourceEntry = state.sources[sourceFile];
  if (!sourceEntry) return shared;
  const conceptMap = buildConceptToSourcesMap(state.sources);
  for (const slug of sourceEntry.concepts) {
    const contributors = conceptMap.get(slug);
    if (contributors && contributors.length > 1) {
      shared.add(slug);
    }
  }
  return shared;
}
export {
  findAffectedSources,
  findLateAffectedSources,
  findReconciliationSlugs,
  findSharedConcepts
};
