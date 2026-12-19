import { useParams } from 'react-router-dom';
import PersonSpeechSearch from '../components/people/PersonSpeechSearch';

/** One person: their episodes, speaking analytics and searchable speech. */
export default function PersonPage() {
  const { identityId } = useParams();
  const id = Number(identityId);
  if (!Number.isInteger(id) || id <= 0) return null;
  return <PersonSpeechSearch identityId={id} />;
}
