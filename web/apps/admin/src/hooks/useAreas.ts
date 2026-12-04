import { useQuery } from "@tanstack/react-query";
import { fetchAreas } from "../lib/portal";

export function useAreas() {
  return useQuery({
    queryKey: ["areas"],
    queryFn: ({ signal }) => fetchAreas(signal),
    staleTime: 60_000,
  });
}
