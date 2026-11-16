import { createContext, useContext } from "react"

/** True inside the settings form of a step that another step holds. */
export const InsideHeldStep = createContext(false)

/** Whether the surrounding form is the form of a held step. */
export function useInsideHeldStep(): boolean {
  return useContext(InsideHeldStep)
}
