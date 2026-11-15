// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
import type { AcademyVideo } from './academyTypes';
import type { RecommendationContext } from './academy';

export function dashboardVideos(
  _ctx: RecommendationContext,
  _count: number,
  _videos: AcademyVideo[] = [],
): AcademyVideo[] {
  return [];
}

export default function DashboardVideosStrip(_props: { count?: number }) {
  return null;
}
