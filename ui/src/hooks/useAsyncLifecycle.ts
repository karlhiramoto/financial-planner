import { useEffect, useRef, type MutableRefObject } from 'react';

/**
 * Track whether the component is currently mounted so async callbacks never set state after unmount.
 */
export function useMountedRef(): MutableRefObject<boolean> {
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  return mountedRef;
}
