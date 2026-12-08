"use client";

import Link from 'next/link';
import { useDeferredValue, useMemo, useState } from 'react';
import { z } from 'zod';

import { Modal } from '@/components/ui/modal';
import { SortableHeader } from '@/components/ui/sortable-header';
import { CategorySelect } from '@/features/gestion/components/category-select';
import { useCreateProduct, useProducts, useProductCategories, useUpdateProduct } from '@/features/gestion/hooks';
import type { Product } from '@/features/gestion/types';
import { ApiError } from '@/lib/api/client';
import { useTableSort, sortArray, type ColumnConfig } from '@/lib/table/useTableSort';

const productFormSchema = z.object({
    category_id: z.string().optional().nullable(),
    name: z.string().min(2, 'El nombre es obligatorio'),
    sku: z.string().optional(),
    barcode: z.string().optional(),
    cost: z.string().min(1, 'Ingresá un costo'),
    price: z.string().min(1, 'Ingresá un precio'),
    stock_min: z.string().min(1, 'Definí un stock mínimo'),
});

type FormState = z.infer<typeof productFormSchema>;

const emptyForm: FormState = {
    category_id: null,
    name: '',
    sku: '',
    barcode: '',
    cost: '',
    price: '',
    stock_min: '',
};

function formatCurrency(value: string) {
    const numeric = Number(value);
    if (Number.isNaN(numeric)) {
        return '$0';
    }
    return new Intl.NumberFormat('es-AR', { style: 'currency', currency: 'ARS', minimumFractionDigits: 0, maximumFractionDigits: 2 }).format(numeric);
}

function formatQuantity(value: string) {
    const numeric = Number(value);
    if (Number.isNaN(numeric)) {
        return '0';
    }
    return numeric.toLocaleString('es-AR', { minimumFractionDigits: 0, maximumFractionDigits: 2 });
}

type ProductsClientProps = {
    canManage: boolean;
    canViewCost: boolean;
};


/** IMP-1: el servidor explica por qué no se puede activar (precio pendiente). */
function activationErrorText(error: unknown): string | null {
    if (!(error instanceof ApiError) || error.status !== 400) return null;
    const payload = error.payload as { is_active?: unknown } | undefined;
    const detail = payload?.is_active;
    if (Array.isArray(detail) && typeof detail[0] === 'string') return detail[0];
    if (typeof detail === 'string') return detail;
    return null;
}

export function ProductsClient({ canManage, canViewCost }: ProductsClientProps) {
    const [search, setSearch] = useState('');
    const deferredSearch = useDeferredValue(search);
    const [includeInactive, setIncludeInactive] = useState(false);
    const [categoryFilter, setCategoryFilter] = useState<string | null | undefined>(undefined);
    const [modalOpen, setModalOpen] = useState(false);
    const [form, setForm] = useState<FormState>(emptyForm);
    const [editing, setEditing] = useState<Product | null>(null);
    const [errors, setErrors] = useState<Record<string, string>>({});
    const [feedback, setFeedback] = useState<string>('');
    const [permissionNotice, setPermissionNotice] = useState<string>('');

    const productsQuery = useProducts(deferredSearch, includeInactive, categoryFilter);
    const categoriesQuery = useProductCategories('');
    const createMutation = useCreateProduct();
    const updateMutation = useUpdateProduct();

    const isSaving = createMutation.isPending || updateMutation.isPending;

    const products = useMemo(() => productsQuery.data ?? [], [productsQuery.data]);
    const categories = useMemo(() => categoriesQuery.data ?? [], [categoriesQuery.data]);

    // Configuración de columnas para ordenamiento
    const columnConfigs: Record<string, ColumnConfig<Product>> = useMemo(() => ({
        name: {
            accessor: 'name',
            sortType: 'string',
        },
        category: {
            accessor: (product) => product.category?.name ?? '',
            sortType: 'string',
        },
        sku: {
            accessor: 'sku',
            sortType: 'string',
        },
        price: {
            accessor: 'price',
            sortType: 'number',
        },
        stock_min: {
            accessor: 'stock_min',
            sortType: 'number',
        },
        is_active: {
            accessor: 'is_active',
            sortType: 'boolean',
        },
    }), []);

    // Hook de ordenamiento (client-side)
    const { sortKey, sortDir, onToggleSort } = useTableSort({
        defaultSortKey: 'name',
        defaultSortDir: 'asc',
        persistInUrl: true,
    });

    // Aplicar ordenamiento
    const sortedProducts = useMemo(() => {
        return sortArray(products, sortKey, sortDir, columnConfigs);
    }, [products, sortKey, sortDir, columnConfigs]);

    const handleOpenCreate = () => {
        if (!canManage) {
            setPermissionNotice('Tu rol no tiene permiso para crear productos.');
            return;
        }
        setEditing(null);
        setForm({ ...emptyForm });
        setErrors({});
        setFeedback('');
        setModalOpen(true);
    };

    const handleOpenEdit = (product: Product) => {
        if (!canManage) {
            setPermissionNotice('Tu rol no tiene permiso para editar productos.');
            return;
        }
        setEditing(product);
        setForm({
            category_id: product.category?.id ?? null,
            name: product.name,
            sku: product.sku ?? '',
            barcode: product.barcode ?? '',
            cost: product.cost ?? '',
            price: product.price ?? '',
            stock_min: product.stock_min ?? '',
        });
        setErrors({});
        setFeedback('');
        setModalOpen(true);
    };

    const handleCloseModal = () => {
        setModalOpen(false);
    };

    async function handleSubmit() {
        if (!canManage) {
            setPermissionNotice('Tu rol no tiene permiso para modificar productos.');
            return;
        }
        const parsed = productFormSchema.safeParse(form);
        if (!parsed.success) {
            const fieldErrors: Record<string, string> = {};
            parsed.error.errors.forEach((err) => {
                if (err.path[0]) {
                    fieldErrors[err.path[0] as string] = err.message;
                }
            });
            setErrors(fieldErrors);
            return;
        }
        setErrors({});

        const payload = {
            category_id: parsed.data.category_id || null,
            name: parsed.data.name,
            sku: parsed.data.sku || undefined,
            barcode: parsed.data.barcode || undefined,
            cost: Number(parsed.data.cost),
            price: Number(parsed.data.price),
            stock_min: Number(parsed.data.stock_min),
        };

        try {
            if (editing) {
                await updateMutation.mutateAsync({ id: editing.id, payload });
                setFeedback('Producto actualizado.');
            } else {
                await createMutation.mutateAsync(payload);
                setFeedback('Producto creado.');
            }
            setModalOpen(false);
        } catch (error) {
            if (error instanceof ApiError && error.status === 403) {
                setPermissionNotice('Tu rol no tiene permiso para esta acción.');
            } else {
                setFeedback('No pudimos guardar los cambios.');
            }
        }
    }

    async function handleToggleActive(product: Product) {
        if (!canManage) {
            setPermissionNotice('Tu rol no tiene permiso para esta acción.');
            return;
        }
        try {
            await updateMutation.mutateAsync({ id: product.id, payload: { is_active: !product.is_active } });
        } catch (error) {
            if (error instanceof ApiError && error.status === 403) {
                setPermissionNotice('Tu rol no tiene permiso para esta acción.');
            } else {
                setFeedback(activationErrorText(error) ?? 'No pudimos actualizar el estado.');
            }
        }
    }

    return (
        <>            <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between mb-4">
                <div className="flex items-center gap-3">
                    <label className="flex items-center gap-2 text-sm text-slate-500">
                        <input
                            type="checkbox"
                            checked={includeInactive}
                            onChange={(event) => setIncludeInactive(event.target.checked)}
                            className="size-4 rounded border-slate-300 text-slate-900 focus:ring-slate-500"
                        />
                        Mostrar inactivos
                    </label>
                </div>
                {canManage && (
                    <button
                        type="button"
                        onClick={handleOpenCreate}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white shadow-sm hover:bg-slate-800"
                    >
                        Nuevo producto
                    </button>
                )}
            </div>
            {!canManage && (
                <p className="mb-4 rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-600">
                    Tu rol puede consultar el catálogo pero no crear ni editar productos.
                </p>
            )}
            <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                <div className="flex flex-col gap-3 mb-4">
                    <div className="flex flex-col gap-3 md:flex-row md:items-center">
                        <input
                            type="search"
                            value={search}
                            onChange={(event) => setSearch(event.target.value)}
                            placeholder="Buscar por nombre o SKU"
                            className="flex-1 rounded-xl border border-slate-200 px-4 py-2 text-sm focus:border-slate-900 focus:outline-none"
                        />
                        <div className="flex gap-2">
                            <select
                                value={categoryFilter ?? ''}
                                onChange={(e) => {
                                    const val = e.target.value;
                                    setCategoryFilter(val === '' ? undefined : val === 'null' ? null : val);
                                }}
                                className="rounded-xl border border-slate-200 px-4 py-2 text-sm focus:border-slate-900 focus:outline-none"
                                aria-label="Filtrar por categoría"
                            >
                                <option value="">Todas las categorías</option>
                                <option value="null">Sin categoría</option>
                                {categories.map((cat) => (
                                    <option key={cat.id} value={cat.id}>
                                        {cat.name}
                                    </option>
                                ))}
                            </select>
                            <Link
                                href="/app/gestion/productos/categorias"
                                className="rounded-xl border border-slate-300 px-4 py-2 text-sm text-slate-600 hover:border-slate-900 hover:text-slate-900 flex items-center whitespace-nowrap"
                                title="Administrar categorías"
                            >
                                Administrar
                            </Link>
                        </div>
                    </div>
                    <div className="text-right text-sm">
                        {productsQuery.isError && <p className="text-rose-600">No pudimos cargar los productos.</p>}
                        {feedback && <p className="text-slate-500">{feedback}</p>}
                        {permissionNotice && <p className="text-rose-600">{permissionNotice}</p>}
                    </div>
                </div>
                <div className="mt-4 overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-100 text-sm">
                        <thead>
                            <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                <SortableHeader
                                    label="Producto"
                                    sortKey="name"
                                    activeSortKey={sortKey}
                                    sortDir={sortDir}
                                    onToggleSort={onToggleSort}
                                />
                                <SortableHeader
                                    label="Categoría"
                                    sortKey="category"
                                    activeSortKey={sortKey}
                                    sortDir={sortDir}
                                    onToggleSort={onToggleSort}
                                />
                                <SortableHeader
                                    label="SKU"
                                    sortKey="sku"
                                    activeSortKey={sortKey}
                                    sortDir={sortDir}
                                    onToggleSort={onToggleSort}
                                />
                                <SortableHeader
                                    label="Precio"
                                    sortKey="price"
                                    activeSortKey={sortKey}
                                    sortDir={sortDir}
                                    onToggleSort={onToggleSort}
                                />
                                <SortableHeader
                                    label="Stock min."
                                    sortKey="stock_min"
                                    activeSortKey={sortKey}
                                    sortDir={sortDir}
                                    onToggleSort={onToggleSort}
                                />
                                <SortableHeader
                                    label="Estado"
                                    sortKey="is_active"
                                    activeSortKey={sortKey}
                                    sortDir={sortDir}
                                    onToggleSort={onToggleSort}
                                />
                                {canManage ? <th className="px-3 py-2" /> : null}
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {productsQuery.isLoading && (
                                <tr>
                                    <td colSpan={7} className="px-3 py-6 text-center text-slate-500">
                                        Cargando productos...
                                    </td>
                                </tr>
                            )}
                            {!productsQuery.isLoading && sortedProducts.length === 0 && (
                                <tr>
                                    <td colSpan={7} className="px-3 py-6 text-center text-slate-500">
                                        {categoryFilter !== undefined 
                                            ? 'No hay productos en esta categoría.' 
                                            : 'No encontramos productos.'}
                                    </td>
                                </tr>
                            )}
                            {sortedProducts.map((product) => (
                                <tr key={product.id} className="text-slate-700">
                                    <td className="px-3 py-3">
                                        <p className="font-medium">{product.name}</p>
                                        {product.barcode && <p className="text-xs text-slate-400">EAN {product.barcode}</p>}
                                    </td>
                                    <td className="px-3 py-3 text-slate-500">
                                        {product.category ? (
                                            <span className="inline-flex items-center rounded-full bg-slate-100 px-2.5 py-0.5 text-xs font-medium text-slate-800">
                                                {product.category.name}
                                            </span>
                                        ) : (
                                            <span className="text-slate-400">Sin categoría</span>
                                        )}
                                    </td>
                                    <td className="px-3 py-3 text-slate-500">{product.sku || '—'}</td>
                                    <td className="px-3 py-3">
                                        {product.price_pending ? (
                                            <span className="rounded-full bg-amber-100 px-3 py-1 text-xs font-semibold text-amber-800">
                                                Precio pendiente
                                            </span>
                                        ) : (
                                            formatCurrency(product.price)
                                        )}
                                    </td>
                                    <td className="px-3 py-3">{formatQuantity(product.stock_min)}</td>
                                    <td className="px-3 py-3">
                                        <span
                                            className={`rounded-full px-3 py-1 text-xs font-semibold ${product.is_active ? 'bg-emerald-100 text-emerald-700' : 'bg-slate-200 text-slate-600'
                                                }`}
                                        >
                                            {product.is_active ? 'Activo' : 'Inactivo'}
                                        </span>
                                    </td>
                                    {canManage ? (
                                        <td className="px-3 py-3">
                                            <div className="flex gap-2 text-xs font-semibold">
                                                <button
                                                    type="button"
                                                    onClick={() => handleOpenEdit(product)}
                                                    className="rounded-full border border-slate-200 px-3 py-1 text-slate-600 hover:border-slate-900 hover:text-slate-900"
                                                >
                                                    Editar
                                                </button>
                                                <button
                                                    type="button"
                                                    onClick={() => handleToggleActive(product)}
                                                    className="rounded-full border border-slate-200 px-3 py-1 text-slate-600 hover:border-slate-900 hover:text-slate-900"
                                                >
                                                    {product.is_active ? 'Desactivar' : 'Activar'}
                                                </button>
                                            </div>
                                        </td>
                                    ) : null}
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            </div>
            <Modal open={modalOpen} onClose={handleCloseModal} title={editing ? 'Editar producto' : 'Nuevo producto'}>
                <div className="mb-4">
                    <CategorySelect
                        value={form.category_id}
                        onChange={(value) => setForm((prev) => ({ ...prev, category_id: value }))}
                        disabled={isSaving}
                        error={errors.category_id}
                    />
                </div>
                <div className="grid gap-4 md:grid-cols-2">
                    <label className="text-sm font-medium text-slate-700">
                        Nombre <span className="text-rose-600" aria-hidden="true">*</span>
                        <span className="sr-only">Campo obligatorio</span>
                        <input
                            type="text"
                            value={form.name}
                            onChange={(event) => setForm((prev) => ({ ...prev, name: event.target.value }))}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                            required
                            aria-required="true"
                        />
                        {errors.name && <span className="text-xs text-rose-600">{errors.name}</span>}
                    </label>
                    <label className="text-sm font-medium text-slate-700">
                        SKU
                        <input
                            type="text"
                            value={form.sku}
                            onChange={(event) => setForm((prev) => ({ ...prev, sku: event.target.value }))}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                        />
                    </label>
                </div>
                <div className="grid gap-4 md:grid-cols-2">
                    <label className="text-sm font-medium text-slate-700">
                        Código de barras
                        <input
                            type="text"
                            value={form.barcode}
                            onChange={(event) => setForm((prev) => ({ ...prev, barcode: event.target.value }))}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                        />
                    </label>
                    <label className="text-sm font-medium text-slate-700">
                        Stock mínimo <span className="text-rose-600" aria-hidden="true">*</span>
                        <span className="sr-only">Campo obligatorio</span>
                        <input
                            type="number"
                            min="0"
                            step="0.01"
                            value={form.stock_min}
                            onChange={(event) => setForm((prev) => ({ ...prev, stock_min: event.target.value }))}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                            required
                            aria-required="true"
                        />
                        {errors.stock_min && <span className="text-xs text-rose-600">{errors.stock_min}</span>}
                    </label>
                </div>
                <div className="grid gap-4 md:grid-cols-2">
                    {canViewCost ? (
                        <label className="text-sm font-medium text-slate-700">
                            Costo <span className="text-rose-600" aria-hidden="true">*</span>
                            <span className="sr-only">Campo obligatorio</span>
                            <input
                                type="number"
                                min="0"
                                step="0.01"
                                value={form.cost}
                                onChange={(event) => setForm((prev) => ({ ...prev, cost: event.target.value }))}
                                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                                required
                                aria-required="true"
                            />
                            {errors.cost && <span className="text-xs text-rose-600">{errors.cost}</span>}
                            {editing?.cost_pending ? (
                                <span className="mt-1 block text-xs text-amber-700">
                                    Costo pendiente desde la importación: el 0 no es un dato. Cargá el costo real.
                                </span>
                            ) : null}
                        </label>
                    ) : null}
                    <label className="text-sm font-medium text-slate-700">
                        Precio <span className="text-rose-600" aria-hidden="true">*</span>
                        <span className="sr-only">Campo obligatorio</span>
                        <input
                            type="number"
                            min="0"
                            step="0.01"
                            value={form.price}
                            onChange={(event) => setForm((prev) => ({ ...prev, price: event.target.value }))}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                            required
                            aria-required="true"
                        />
                        {errors.price && <span className="text-xs text-rose-600">{errors.price}</span>}
                        {editing?.price_pending ? (
                            <span className="mt-1 block text-xs text-amber-700">
                                Precio pendiente desde la importación: el producto no se puede activar ni vender hasta cargar un precio mayor que 0.
                            </span>
                        ) : null}
                    </label>
                </div>
                <div className="flex justify-end gap-3 pt-2">
                    <button
                        type="button"
                        onClick={handleCloseModal}
                        className="rounded-full border border-slate-300 px-5 py-2 text-sm font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                    >
                        Cancelar
                    </button>
                    <button
                        type="button"
                        onClick={handleSubmit}
                        disabled={isSaving}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-60"
                    >
                        {isSaving ? 'Guardando...' : 'Guardar'}
                    </button>
                </div>
            </Modal>
        </>
    );
}
