-- NF de transferência importada como entrada na conta de destino (XML, sem estoque)
alter table transfer_batches add column if not exists dest_entry_id text;
