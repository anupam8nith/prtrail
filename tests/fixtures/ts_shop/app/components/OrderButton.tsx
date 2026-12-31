"use client";

import { placeOrder } from "../actions";

export function OrderButton({ email }: { email: string }) {
  const onClick = async () => {
    await fetch("/api/orders");
    await placeOrder(email, ["book"]);
  };
  return <button onClick={onClick}>Order</button>;
}
