let out = {};
try {
  const r = await eda.sch_Document.save();
  out.saveResult = JSON.stringify(r);
} catch (e) { out.saveError = String(e && e.message || e); }
return out;
