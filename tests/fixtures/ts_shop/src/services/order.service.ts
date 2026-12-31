import { OrderRepo } from "../repos/order.repo";

export interface CreateOrderInput {
  email: string;
  items: string[];
  note?: string;
}

export class OrderService {
  constructor(private readonly repo: OrderRepo) {}

  async create(input: CreateOrderInput) {
    this.checkItems(input);
    return this.repo.insert(input);
  }

  async get(id: string) {
    return this.repo.findById(id);
  }

  private checkItems(input: CreateOrderInput) {
    if (input.items.length === 0) {
      throw new Error("empty order");
    }
  }
}

export const orderService = new OrderService(new OrderRepo());
