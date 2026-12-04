let out = {};
const safe = async (name, fn) => { try { const r = await fn(); out[name] = r; } catch(e) { out[name+'_err'] = String(e && e.message || e); } };
await safe('wires', async () => {
  const a = await eda.sch_PrimitiveWire.getAll();
  return { type: typeof a, isArray: Array.isArray(a), len: Array.isArray(a) ? a.length : null, first: Array.isArray(a) && a[0] ? a[0] : null };
});
await safe('comps', async () => {
  const a = await eda.sch_PrimitiveComponent.getAll();
  return { isArray: Array.isArray(a), len: Array.isArray(a) ? a.length : null, first: Array.isArray(a) && a[0] ? a[0] : null };
});
await safe('pins', async () => {
  const a = await eda.sch_PrimitivePin.getAll();
  return { isArray: Array.isArray(a), len: Array.isArray(a) ? a.length : null, first: Array.isArray(a) && a[0] ? a[0] : null };
});
return out;
