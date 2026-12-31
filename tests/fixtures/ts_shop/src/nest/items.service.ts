import { Injectable } from "@nestjs/common";
import { CreateItemDto } from "./dto";

@Injectable()
export class ItemsService {
  private readonly store = new Map<string, CreateItemDto>();

  create(dto: CreateItemDto) {
    this.store.set(dto.name, dto);
    return dto;
  }

  find(id: string) {
    return this.store.get(id);
  }
}
