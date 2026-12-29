export const U64_MAX = (1n << 64n) - 1n;

export function checkedU64(value: bigint, field: string): bigint {
  if (value < 0n || value > U64_MAX) throw new RangeError(`${field} outside u64 range`);
  return value;
}

export function baseScale(decimals: number): bigint {
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 19) {
    throw new RangeError("Base scale outside u64 range");
  }
  return 10n ** BigInt(decimals);
}

export function checkedOrderQuote(price: bigint, quantity: bigint, baseDecimals: number): bigint {
  const product = checkedU64(price, "Order price") * checkedU64(quantity, "Order quantity");
  return checkedU64(product / baseScale(baseDecimals), "Order quote");
}
