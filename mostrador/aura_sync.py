"""Actualización verificable de una Aura a partir de una revisión del catálogo."""

from dataclasses import dataclass, replace
from pathlib import Path

from mostrador.aura_catalog import (
    AuraError, AuraProduct, Plan, catalog_rows, make_plan, read_links, save_links, verified_links,
)
from mostrador.catalog import Catalog
from mostrador.sync import SyncResult, sync_catalog


@dataclass(frozen=True)
class Preview:
    plan: Plan
    inventory: dict[int, AuraProduct]


@dataclass(frozen=True)
class Result:
    verified: int
    pending: list[int]
    warning: str


class AuraSync:
    def __init__(self, catalog: Catalog, ca_path: Path, transport):
        self.catalog = catalog
        self.ca_path = ca_path
        self.transport = transport
        self.links_path = transport.directory / "catalogo-verificado.json"

    def _refresh_catalog(self):
        result = sync_catalog(self.catalog, self.ca_path)
        if result is SyncResult.BUSY:
            raise AuraError("Mostral está descargando el catálogo. Volvé a intentar cuando termine.")
        if result is SyncResult.OTHER_PROFILE:
            raise AuraError("Pasá la base local a aura-local para sincronizar la Aura.")
        return catalog_rows(self.catalog)

    def prepare(self) -> Preview:
        revision, products = self._refresh_catalog()
        known = read_links(self.links_path)
        inventory = self.transport.read()
        plan = make_plan(revision, products, inventory, known)
        self.links_path.parent.mkdir(parents=True, exist_ok=True)
        save_links(self.links_path, plan.links)
        return Preview(plan, inventory)

    def apply(self, preview: Preview, selected: set[int]) -> Result:
        changes = tuple(change for change in preview.plan.changes if change.plu in selected)
        if not changes or len(changes) != len(selected):
            raise AuraError("Elegí cambios de la vista previa vigente.")
        current = self.catalog.revision()
        if current is None or current.revision != preview.plan.revision:
            raise AuraError("Cambió el catálogo. Revisá las diferencias de nuevo.")
        if self.transport.read() != preview.inventory:
            raise AuraError("La memoria de la Aura cambió. Revisá las diferencias de nuevo.")
        revision, _ = self._refresh_catalog()
        if revision != preview.plan.revision:
            raise AuraError("Cambió el catálogo. Revisá las diferencias de nuevo.")
        warning = ""
        try:
            self.transport.write(changes)
        except (AuraError, OSError) as exc:
            warning = str(exc)
        try:
            inventory = self.transport.read()
        except (AuraError, OSError) as exc:
            return Result(0, sorted(selected), "\n".join(filter(None, (warning, str(exc)))))
        links, pending = verified_links(replace(preview.plan, changes=changes), inventory)
        save_links(self.links_path, links)
        return Result(len(changes) - len(pending), pending, warning)
