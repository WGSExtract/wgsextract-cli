## Changed

- Disk estimates now use a generated Go response model and a closed schema.
  Extra disk-estimate fields are rejected at the Python bridge and during
  development-time contract checks. Dynamic component names, nullable costs,
  resource calculations and existing response bytes are unchanged. The wider
  Estimate and download contracts are unchanged (#2839).
