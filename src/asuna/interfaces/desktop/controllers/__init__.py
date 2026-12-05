"""Controladores de la interfaz Desktop: lógica de coordinación PURA (sin Qt).

Median entre `PresentationFacade` y la vista Brasa mediante un puerto pequeño e
inyectable. La vista recibe snapshots inmutables y expone acciones explícitas;
jamás toca el núcleo, SQLite, `SessionService` ni proveedores.
"""
