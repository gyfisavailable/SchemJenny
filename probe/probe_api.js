const keys = (typeof eda !== 'undefined') ? Object.keys(eda) : null;
return {
  hasEda: typeof eda !== 'undefined',
  total: keys ? keys.length : 0,
  schKeys: keys ? keys.filter(k => /sch|Sch/i.test(k)) : [],
  docKeys: keys ? keys.filter(k => /doc|Doc/i.test(k)) : []
};
