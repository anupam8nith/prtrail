const rows: Record<string, unknown>[] = [];

export class OrderRepo {
  async insert(order: unknown) {
    rows.push(order as Record<string, unknown>);
    return order;
  }

  async findById(id: string) {
    return rows.find((r) => r.id === id);
  }
}
