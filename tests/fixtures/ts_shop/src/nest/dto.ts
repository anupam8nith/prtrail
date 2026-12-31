import { IsInt, IsOptional, IsString } from "class-validator";

export class CreateItemDto {
  @IsString()
  name: string;

  @IsOptional()
  @IsInt()
  qty?: number;
}
