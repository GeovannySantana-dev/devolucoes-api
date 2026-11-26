-- Lote de volta MS -> SP por peça: cada bipada liga UMA peça (uma unidade de um item devolvido) ao lote.
-- Antes a bipada ligava a devolução inteira: num pedido com duas peças, a outra entrava no lote sem ter sido bipada.
create table if not exists back_batch_pieces (
  id uuid primary key default gen_random_uuid(),
  batch_id uuid not null references transfer_batches(id) on delete cascade,
  return_item_id uuid not null references return_items(id) on delete cascade,
  created_at timestamptz not null default now()
);
create index if not exists back_batch_pieces_batch_idx on back_batch_pieces (batch_id);
create index if not exists back_batch_pieces_item_idx on back_batch_pieces (return_item_id);
