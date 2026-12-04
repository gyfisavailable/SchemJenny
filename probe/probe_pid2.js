const out = {};
const dump = (name, obj) => {
  try {
    let names = new Set(Object.getOwnPropertyNames(obj));
    let p = Object.getPrototypeOf(obj);
    let depth = 0;
    while (p && depth < 3) { Object.getOwnPropertyNames(p).forEach(n => names.add(n)); p = Object.getPrototypeOf(p); depth++; }
    out[name] = Array.from(names).filter(n => /proj|id|uuid|name/i.test(n)).slice(0, 40);
  } catch(e) { out[name+'_err'] = String(e.message||e); }
};
if (eda.dmt_SourceProject) dump('srcProject', eda.dmt_SourceProject);
if (eda.dmt_Project) dump('dmtProject', eda.dmt_Project);
return out;
