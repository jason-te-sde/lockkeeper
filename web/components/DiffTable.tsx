import type { FieldDiff } from "@/lib/api";

function Side({ value }: { value: string | null }) {
  if (value === null) return <span className="italic text-gray-500">(none)</span>;
  return <span>{value}</span>;
}

export function DiffTable({ diff }: { diff: FieldDiff[] }) {
  if (diff.length === 0) return <p className="text-sm text-gray-500">No field changes.</p>;
  return (
    <table className="w-full text-sm">
      <tbody>
        {diff.map((d) => (
          <tr key={d.field} className="border-t border-gray-200 dark:border-gray-700">
            <th scope="row" className="py-1 pr-3 text-left font-medium align-top">
              {d.field}
            </th>
            <td className="py-1 pr-2 align-top">
              <Side value={d.before} />
            </td>
            <td className="py-1 pr-2 align-top" aria-hidden="true">
              →
            </td>
            <td className="py-1 align-top font-medium">
              <Side value={d.after} />
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
