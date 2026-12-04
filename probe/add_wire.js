let out = {};
try {
  const r = await eda.sch_SourcePrimitiveWire.add([0, 0, 10, 0], { net: "TEST_NET" });
  out.add = JSON.stringify(r);
  if (eda.sch_SourceDocument && eda.sch_SourceDocument.waitForPersistReady) {
    await eda.sch_SourceDocument.waitForPersistReady();
    out.persisted = true;
  }
} catch (e) { out.error = String(e && e.message || e); }
return out;
